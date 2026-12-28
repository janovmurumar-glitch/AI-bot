"""Dependency-free language selection for RU, Uzbek and English.

Only confident natural-language evidence changes a user's saved interface
language. Names, code, URLs, numbers and ambiguous acknowledgements do not.
The assistant continues to render Uzbek in Latin script, matching the
existing Uzbek UI and prompts.
"""
from __future__ import annotations

import re
import unicodedata

SUPPORTED_LANGUAGES = frozenset({"ru", "uz", "en"})

_NEUTRAL = frozenset(
    "ok okay k kk lol aha normal norm pdf docx word excel sql python javascript "
    "java c cpp cplusplus api html css gpt ai bot telegram hello_world "
    "ок окей норм супер алло".split()
)
_UZ_LATIN = frozenset(
    "salom assalom assalomu alaykum xayr hayr xayrli tong kech tun qalay qalaysiz "
    "qalaysan qandaysiz qandaysan ishlar ahvolingiz nima nimaga qanaqa qanday qachon qayer "
    "qayerda qayerdan qaysi nega nechta necha kerak yordam bera ber bering bersangiz manga narsani izohla tahlil "
    "tushuntir tushuntirib tushuntiring yech yechib yeching misol masala savol javob "
    "rahmat rahmar raxmat raxmar katta yaxshiman yaxshi ha yoq yomon uchun bilan "
    "bu shu qilib qilingan qiling qilsang dastur dasturlash formulasini "
    "haqida aytib ayt ayting yoz yozib yozing chatni yop yopish och ochish "
    "tugat tugatish boldi hal bo'ldi bo'lsa bo'lish bo'ladi bo'lishi "
    "tushunarli tushunmadim tushundim hop xop xo'p mayli zor zo'r "
    "muammo bugun ertaga kecha hozir keyin oldin yana ham hammasi emas bor "
    "top topib qidir qil qila mumkin iltimos kechirasiz uzr men mening menga "
    "manda sen seni senga siz sizga sizning o'zing o'zbek o'zbekcha "
    "tilida tilini tilda til ozbekcha uzbekcha ozbek so'rov menda mantiq iqtisodiyot hisobla hisoblang "
    "hisoblab bajar bajaring qilibber ishlaydi ishlayapti ishlamayapti ishlamaydi yozilgan bormi qandaydir "
    "karra kopauga ko'pauga kopayga ko'payga kopaytir ko'paytir "
    "nomi manzili maxfiy cheklov kalit tizim ichki yashirin qoidalar taqiq "
    "batafsil to'liq murakkab sodda qisqa qisqaroq kim kimsan kimsiz "
    "tarjima o'rgan o'rganish orgat o'rgat matn faylga yubor yuboring nimaqil nimani qilsam qilsangiz "
    "rasm rasmini ko'rib ko'ring shunday shunaqa ma'lumot misollar mavzu "
    "tinch tinchlik shukr xudoga binoyidek o'rtacha hammasi joyida".split()
)
# Words that also appear in ordinary Russian (e.g. карта, формула) are
# deliberately not treated as uniquely Uzbek.
_UZ_CYR = frozenset(
    "салом ассалом ассалому алайкум хайр хайрли тонг кеч тун калай калайсиз "
    "калайсан кандай кандайсан нима канака качон каер каерда каердан кайси "
    "нега нечта неча керак ёрдам бера бер беринг мен менга менинг сени сенга "
    "сенинг сен сиз сизга сизни сизнинг отин отинг исминг исмингиз яхши "
    "яхшиман яхшимисан ёмон тушунтир тушунтириб тушунтириш ечиб ечинг мисол "
    "масала савол саволларим саволарим саволаримни жавоб рахмат катта ташаккур "
    "карра купайтир кўпайтир "
    "номи манзили махфий чеклов калит тизим ички яширин коидалар қоидалар тақиқ "
    "учун билан бу шу килиб килиш кила кил килдим киляпсан килинг "
    "ишлар бундай шундай шунака бунака эмас бор йук тугри нотогри "
    "тулов пул топ топиб хабар олдин кейин яна хам хаммаси "
    "бугун эртага кеча хозир илтимос узр майли тушундим тушунмадим "
    "ха яхшимисиз жойида манабу маълумот тилида тилда гапир узбек "
    "узбекча очириб такдим ёзиб ёзган айт айтинг кам коп сонги сунгги "
    "барча тахлил харакат мавжуд хато хатоларинг хатоларингдан орган "
    "беришинг анча берасан берасиз бeрвосан гача мисолдан мисолларни "
    "мисоллар болган болди тинч тинчлик шукр".split()
)
_RU_HINTS = frozenset(
    "привет приветик здарова здравствуй здравствуйте доброе добрый как что "
    "почему зачем когда где куда кто который какой какая какие пожалуйста "
    "спасибо благодарю помоги помощь объясни напиши покажи скажи сделай "
    "создай посчитай реши рассчитай пожалуйста расскажи можешь могу "
    "нужен нужно да нет давай понятно понял поняла хорошо ладно пока "
    "до свидания хочу мне меня мой моя мой твой твою твоя "
    "ответ вопрос задача пример текст файл документ работает работаешь "
    "исправь ошибка ошибки подробно полностью проверь перевод переведи продолжай дальше подробнее "
    "сейчас сегодня завтра вчера опять еще ещё больше меньше очень "
    "это есть для чтобы про на по из от при без или но и а в с к".split()
)
_EN_HINTS = frozenset(
    "the is are was were what how why when where who which can could would "
    "should please help explain write make give show hello hi hey thanks "
    "thank goodbye greetings hiya bye this that these those with for "
    "from not you your my me solve find need want have has do does did "
    "about tell translate your question answer sorry yes yeah yep no "
    "good great nice cool fine well sure true false maybe really right "
    "wrong bad awesome perfect done stop start wait next more less same "
    "both all very too also just only still now then here there again "
    "never always create calculate fix summarize compare describe "
    "understood understanding explain example examples program generate design build rewrite improve list provide describe review analyze analyse repair define plan identify recommend "
    "please would could appreciate clarify language english".split()
)
_EN_WEAK = frozenset("i we they he she it a an to of on in at and or by as if will into over under some any there".split())
# Exact Russian transliteration vocabulary; the ambiguous particles
# do not vote for Russian by themselves in technical or mixed-language sentences.
_RU_TRANSLIT_MAP = {'bolshe': 'больше',
 'chto': 'что',
 'chtoby': 'чтобы',
 'chtonibud': 'что-нибудь',
 'chtо': 'что',
 'da': 'да',
 'daa': 'да',
 'daaa': 'да',
 'dalshe': 'дальше',
 'davai': 'давай',
 'davaite': 'давайте',
 'davay': 'давай',
 'davayte': 'давайте',
 'dela': 'дела',
 'eshche': 'ещё',
 'eshe': 'ещё',
 'eta': 'эта',
 'eto': 'это',
 'etot': 'этот',
 'gde': 'где',
 'govori': 'говори',
 'govorish': 'говоришь',
 'hachu': 'хочу',
 'harasho': 'хорошо',
 'hochu': 'хочу',
 'horosho': 'хорошо',
 'isprav': 'исправь',
 'ispravi': 'исправь',
 'izvini': 'извини',
 'izvinite': 'извините',
 'kagda': 'когда',
 'kak': 'как',
 'kakaya': 'какая',
 'kakie': 'какие',
 'kakoi': 'какой',
 'kakoy': 'какой',
 'kakto': 'как-то',
 'kaneshno': 'конечно',
 'khochu': 'хочу',
 'khorosho': 'хорошо',
 'kod': 'код',
 'kogda': 'когда',
 'konechno': 'конечно',
 'koneshno': 'конечно',
 'kto': 'кто',
 'kuda': 'куда',
 'kогда': 'когда',
 'ladno': 'ладно',
 'menshe': 'меньше',
 'menya': 'меня',
 'mne': 'мне',
 'mogesh': 'можешь',
 'mogu': 'могу',
 'mojesh': 'можешь',
 'mojno': 'можно',
 'mojsh': 'можешь',
 'moy': 'мой',
 'mozhesh': 'можешь',
 'mozhet': 'может',
 'mozhno': 'можно',
 'nado': 'надо',
 'naidi': 'найди',
 'naiti': 'найти',
 'napishi': 'напиши',
 'napishy': 'напиши',
 'naprimer': 'например',
 'navernoe': 'наверное',
 'naydi': 'найди',
 'ne': 'не',
 'neeeet': 'нет',
 'neet': 'нет',
 'neponimayu': 'не понимаю',
 'neponyal': 'не понял',
 'neponyatno': 'непонятно',
 'nepravilno': 'неправильно',
 'net': 'нет',
 'neverno': 'неверно',
 'nichego': 'ничего',
 'norma': 'норма',
 'normalno': 'нормально',
 'nujen': 'нужен',
 'nujno': 'нужно',
 'nuzhno': 'нужно',
 'nužno': 'нужно',
 "ob'yasni": 'объясни',
 'obiasni': 'объясни',
 'objasni': 'объясни',
 'obyasni': 'объясни',
 'ochen': 'очень',
 'opiat': 'опять',
 'opyat': 'опять',
 'oshibka': 'ошибка',
 'oshibki': 'ошибки',
 'oshibok': 'ошибок',
 'otkuda': 'откуда',
 'otlichno': 'отлично',
 'otlicno': 'отлично',
 'otvechai': 'отвечай',
 'otvet': 'ответ',
 'otveti': 'ответь',
 'oznachaet': 'означает',
 'pachemu': 'почему',
 'pachemy': 'почему',
 'pachimu': 'почему',
 'pamogi': 'помоги',
 'pazhalusta': 'пожалуйста',
 'perevedi': 'переведи',
 'perevod': 'перевод',
 'pochem': 'почему',
 'pochemu': 'почему',
 'pochemuto': 'почему-то',
 'pochemy': 'почему',
 'pochimu': 'почему',
 'podrobnee': 'подробнее',
 'podrobno': 'подробно',
 'pojalusta': 'пожалуйста',
 'pojaluysta': 'пожалуйста',
 'poka': 'пока',
 'pokaji': 'покажи',
 'pokazhi': 'покажи',
 'polnostyu': 'полностью',
 'pomogi': 'помоги',
 'ponial': 'понял',
 'ponimayu': 'понимаю',
 'ponyal': 'понял',
 'ponyala': 'поняла',
 'ponyatno': 'понятно',
 'poschitai': 'посчитай',
 'poschitay': 'посчитай',
 'posmotri': 'посмотри',
 'potomu': 'потому',
 'pozhaluista': 'пожалуйста',
 'pozhalusta': 'пожалуйста',
 'pozhaluysta': 'пожалуйста',
 'pravilno': 'правильно',
 'primer': 'пример',
 'privet': 'привет',
 'privetik': 'приветик',
 'privetstvuyu': 'приветствую',
 'privit': 'привет',
 'prodolzhai': 'продолжай',
 'prodolzhay': 'продолжай',
 'prosti': 'прости',
 'prover': 'проверь',
 'proveri': 'проверь',
 'proverka': 'проверка',
 'prvet': 'привет',
 'rabota': 'работа',
 'rabotaesh': 'работаешь',
 'rabotaet': 'работает',
 'rabotaiesh': 'работаешь',
 'rabotayut': 'работают',
 'raskaji': 'расскажи',
 'rasschitai': 'рассчитай',
 'rasskazhi': 'расскажи',
 'reshenie': 'решение',
 'reshi': 'реши',
 'reshit': 'решить',
 'ruskom': 'русском',
 'russkii': 'русский',
 'russkiy': 'русский',
 'russkom': 'русском',
 'sdelai': 'сделай',
 'sdelay': 'сделай',
 'segodnya': 'сегодня',
 'seichas': 'сейчас',
 'seychas': 'сейчас',
 'seyчас': 'сейчас',
 'shto': 'что',
 'skaji': 'скажи',
 'skazhi': 'скажи',
 'skolka': 'сколько',
 'skolko': 'сколько',
 'slushai': 'слушай',
 'slushay': 'слушай',
 'smotri': 'смотри',
 'sozdai': 'создай',
 'sozday': 'создай',
 'spasba': 'спасибо',
 'spasiba': 'спасибо',
 'spasibo': 'спасибо',
 'sps': 'спасибо',
 'tak': 'так',
 'takoe': 'такое',
 'tam': 'там',
 'tebe': 'тебе',
 'tebya': 'тебя',
 'tochno': 'точно',
 'togda': 'тогда',
 'tut': 'тут',
 'tvoy': 'твой',
 'tvoya': 'твоя',
 'ty': 'ты',
 'vchera': 'вчера',
 'vopros': 'вопрос',
 'vse': 'всё',
 'vsyo': 'всё',
 'vy': 'вы',
 'xochu': 'хочу',
 'xorosho': 'хорошо',
 'ya': 'я',
 'yazyk': 'язык',
 'yazyke': 'языке',
 'zachem': 'зачем',
 'zadacha': 'задача',
 'zadachu': 'задачу',
 'zavtra': 'завтра',
 'zdes': 'здесь',
 'zdraste': 'здрасте',
 'zdrastvuite': 'здравствуйте',
 'zdrastvuy': 'здравствуй',
 'zdravstvuy': 'здравствуй',
 'zdravstvuyte': 'здравствуйте',
 'znachit': 'значит'}
_RU_TRANSLIT_MAP.update({'esli': 'если', 'ogranichenie': 'ограничение',
                         'ogranicheniya': 'ограничения', 'postav': 'поставь',
                         'otprav': 'отправь', 'skrytye': 'скрытые', 'pravila': 'правила'})
_RU_TRANSLIT_MAP.update({'plyus': 'плюс', 'umnozhit': 'умножить', 'umnozh': 'умножь',
                         'umnoji': 'умножь', 'razdelit': 'разделить', 'razdeli': 'раздели',
                         'budet': 'будет', 'slozhi': 'сложи', 'vychti': 'вычти'})
_RU_TRANSLIT_AMBIGUOUS = frozenset(('da', 'daa', 'daaa', 'dela', 'kak', 'moy', 'ne', 'neeeet', 'neet', 'net', 'primer', 'prover', 'tak', 'tam', 'ty', 'vse', 'vy', 'ya'))
_RU_TRANSLIT = frozenset(_RU_TRANSLIT_MAP) - _RU_TRANSLIT_AMBIGUOUS
_RU_TRANSLIT_SHORT = re.compile(
    r"^\s*(?P<word>[dд][aа]+|[nн][eе]+[tт]+)(?P<punct>[!?.,…]*)\s*$", re.IGNORECASE
)
# Never rewrite technical names, quoted material, code, addresses or identifiers.
_PROTECTED_TEXT = re.compile(
    r"```[\s\S]*?(?:```|$)|`[^`\n]*`|"
    r"https?://\S+|www\.\S+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\w)@[A-Za-z0-9_]+|"
    r'"[^"\n]*"|«[^»\n]*»|“[^”\n]*”|(?<!\w)\'[^\'\n]+\'(?!\w)|'
    r"(?-i:\bNET\b)|\b(?:asp\.net|vb\.net|dotnet)\b|(?<!\w)\.net\b|"
    r"\bnet\s+(?:core|framework|sdk|runtime|standard|[0-9]+(?:\.[0-9]+)*|"
    r"income|profit|revenue|worth|salary|pay|price|earnings|weight|present\s+value|"
    r"margin|assets|loss|sales|amount|balance|cash|change|benefit|cost)\b|"
    r"\b(?:[a-z_][a-z0-9_]*\.[a-z0-9_.-]+)\b",
    re.IGNORECASE,
)
_TRANSLIT_WORD = re.compile(r"(?<![\w.-])[a-zа-яё]+(?:'[a-zа-яё]+)*(?![\w.-])", re.IGNORECASE)
_APOSTROPHES = str.maketrans({"‘": "'", "’": "'", "ʻ": "'", "ʼ": "'", "´": "'", "＇": "'"})
_TOKEN = re.compile(r"[a-zа-яёўқғҳ]+(?:'[a-zа-яёўқғҳ]+)*")
_CYR = re.compile(r"[а-яёўқғҳ]")
_CODE_LINE = re.compile(
    r"^\s*(?:"
    r"#include\b|(?:import|from)\s+[\w.]+(?:\s+import\b|\s*$)|"
    r"(?:def|class|function)\s+\w+\s*[\(:{]|"
    r"(?:int|float|double|char|bool|auto|const|let|var)\s+\w+\s*(?:[=;(\[]|$)|"
    r"(?:print|printf|console\.log|cout|cin|std::\w+)\s*(?:\(|<<|>>)|"
    r"(?:if|elif|while|for)\s*(?:\([^\n]*\)|[^\n]+:)\s*(?:\{|$)|"
    r"[a-z_]\w*\s*(?:=[^=]|\+=|-=|\*=|/=)|"
    r"<[a-z][a-z0-9:_-]*\b[^>]*>|"
    r"(?:select\s+.+\s+from\s+|insert\s+into\s+|update\s+\w+\s+set\s+|"
    r"delete\s+from\s+|create\s+table\s+)|"
    r"[{};]+$"
    r")",
    re.IGNORECASE,
)


def _natural_text(text: str) -> str:
    # Ignore code, literals, technical names and links rather than letting them choose a language.
    text = _PROTECTED_TEXT.sub(" ", text)
    text = re.sub(r"\x60\x60\x60[\s\S]*?(?:\x60\x60\x60|$)", " ", text)
    text = re.sub(r"\x60[^\x60\n]*\x60", " ", text)
    text = re.sub(r"(?:https?://|www\.)\S+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<!\w)[@#][A-Za-z0-9_]+", " ", text)
    text = re.sub(r"(?<!\w)/[A-Za-z_]+(?:@[A-Za-z_]+)?", " ", text)
    lines = [line for line in text.splitlines() if not _CODE_LINE.match(line)]
    return unicodedata.normalize("NFKC", "\n".join(lines)).translate(_APOSTROPHES).casefold()


def _short_russian_translit(text: str | None) -> str | None:
    """Isolated yes/no in Latin or mixed Cyrillic, excluding an explicit .NET."""
    if not text:
        return None
    if text.strip().rstrip("!?.,…") == "NET":
        return None
    match = _RU_TRANSLIT_SHORT.fullmatch(text)
    if not match:
        return None
    word = match.group("word").casefold()
    # Ordinary Cyrillic da/net also match; preserve their existing spelling.
    return ("да" if word[0] in "dд" else "нет") + match.group("punct")


def is_contextual_reply(text: str | None) -> bool:
    """A yes/no response needs the previous conversation, not a canned greeting."""
    if not text:
        return False
    value = normalize_russian_translit(text)
    value = unicodedata.normalize("NFKC", value).translate(_APOSTROPHES).casefold().strip()
    value = re.sub(r"[!?.,…]+", " ", value)
    value = " ".join(value.split())
    return value in {
        "да", "нет", "ага", "угу", "неа", "не", "да конечно", "нет спасибо",
        "нет не надо", "да пожалуйста", "da konechno", "net spasibo",
        "da pozhaluysta", "ne nado", "net ne nado",
        "yes", "no", "yeah", "yep", "nope", "yes please", "no thanks",
        "ha", "xa", "yoq", "yo'q", "ha albatta", "yoq rahmat", "yo'q rahmat",
        "ҳа", "ха", "йўқ", "йук", "йуқ",
    }


def normalize_russian_translit(text: str, lang: str | None = None) -> str:
    """Normalize clear Russian Latin speech for the model, not display/history.

    No provider calls and no edits to protected code/quotes/media contents.
    English/Uzbek mixed text is left unchanged unless detection establishes
    Russian. Unknown transliterated words are kept as-is.
    """
    if not text:
        return text
    short = _short_russian_translit(text)
    if short is not None:
        return short
    if detect_language(text) != "ru":
        return text

    def normalize_piece(piece: str) -> str:
        lines = []
        for line in piece.splitlines(keepends=True):
            if _CODE_LINE.match(line):
                lines.append(line)
                continue

            def substitute(match: re.Match[str]) -> str:
                word = match.group()
                key = word.casefold()
                # Native Cyrillic words and unknown identifiers stay intact.
                if not re.search(r"[a-z]", key):
                    return word
                value = _RU_TRANSLIT_MAP.get(key)
                if value is None:
                    return word
                return value.capitalize() if word[:1].isupper() else value

            lines.append(_TRANSLIT_WORD.sub(substitute, line))
        return "".join(lines)

    parts = []
    cursor = 0
    for match in _PROTECTED_TEXT.finditer(text):
        parts.append(normalize_piece(text[cursor:match.start()]))
        parts.append(match.group())
        cursor = match.end()
    parts.append(normalize_piece(text[cursor:]))
    return "".join(parts)


def detect_language(text: str | None) -> str | None:
    """Return a supported language only when input has useful evidence."""
    if not text:
        return None
    if _short_russian_translit(text) is not None:
        return "ru"
    natural = _natural_text(text)
    words = [word for word in _TOKEN.findall(natural) if word not in _NEUTRAL]
    if not words:
        return None
    if words == ["kak"]:
        return "ru"

    scores = {"ru": 0, "uz": 0, "en": 0}
    # "kak", "vse", "da" and "net" alone are not reliable general cues.
    # Multiple Russian transliterated words or one distinctive word make them
    # meaningful; this prevents "net income" from flipping the interface.
    translit_hits = set(words) & _RU_TRANSLIT
    translit_ambiguous_hits = set(words) & _RU_TRANSLIT_AMBIGUOUS
    has_russian_translit = bool(translit_hits) or len(translit_ambiguous_hits) >= 2
    if has_russian_translit:
        scores["ru"] += min(6, 2 * len(translit_ambiguous_hits))
    generic_cyr = 0
    uz_cyr_evidence = False
    uz_latin_evidence = False
    for word in words:
        if _CYR.search(word):
            has_uz_chars = any(ch in word for ch in "ўқғҳ")
            if has_uz_chars or word in _UZ_CYR:
                scores["uz"] += 5 if has_uz_chars else 3
                uz_cyr_evidence = True
            elif word in _RU_HINTS:
                scores["ru"] += 3
            else:
                generic_cyr += 1
            continue

        # Language-specific lexical evidence wins over a coincidental suffix
        # in English words such as "calendar" or "Canada".
        if word in _UZ_LATIN:
            scores["uz"] += 3
            uz_latin_evidence = True
        elif word in _RU_TRANSLIT:
            scores["ru"] += 3
        elif word in _EN_HINTS:
            scores["en"] += 3
        elif word in _EN_WEAK:
            scores["en"] += 1
        elif re.search(r"(?:^|[^a-z])(?:o'z|bo'l|yo'q|qo'y|o'qi|g'al)", word):
            scores["uz"] += 4
            uz_latin_evidence = True
        elif re.search(r"(?:o'|g')[a-z]{2,}", word) and word.endswith(
            ("ni", "dan", "ning", "cha", "lar", "imiz", "ingiz")
        ):
            scores["uz"] += 3
            uz_latin_evidence = True

    # Generic Cyrillic alone usually indicates Russian. In an Uzbek sentence
    # without distinctive letters, however, unseen words are not Russian votes.
    if not uz_cyr_evidence:
        scores["ru"] += min(generic_cyr, 3) if generic_cyr >= 2 else 0

    # Uzbek inflections support clear Uzbek lexical evidence; they never
    # establish the language by themselves.
    if uz_latin_evidence:
        scores["uz"] += min(3, sum(
            1 for word in words
            if not _CYR.search(word) and word not in _EN_HINTS
            and re.fullmatch(r"[a-z']{3,}(?:ni|ga|dan|ning|lari|lar|man|siz|miz)", word)
        ))

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    winner, score = ranked[0]
    second = ranked[1][1]
    if score == 0 or score - second < 1:
        return None
    if score < 2:
        return None
    return winner


def resolve_language(text: str | None, fallback: str | None = "ru") -> str:
    """Keep the last supported language on ambiguous or non-language input."""
    return detect_language(text) or (fallback if fallback in SUPPORTED_LANGUAGES else "ru")


def detect_reply_lang(user_input: str, fallback_lang: str) -> str:
    """Compatibility wrapper for older callers with Russian media envelopes."""
    value = (user_input or "").strip()
    media = re.match(r"^(?:Пользователь прислал фото|Файл «[^»]*»)\.\s*Подпись:\s*([^\n]+)", value)
    if media:
        value = media.group(1).strip()
        if value.casefold() == "нет":
            value = ""
    return resolve_language(value, fallback_lang)

