"""Match curated visual descriptions, keeping subject, technique and scene distinct."""
import hashlib
import re
from collections import Counter
from functools import lru_cache

# Shared vocabulary for the Chinese photo annotations and bilingual campaign briefs.
CUES = {
    "猫": "猫|喵|布偶|美短|英短|暹罗|狸花|缅因|加菲|cat|cats|kitten|kittens|feline",
    "狗": "狗|犬|汪|金毛|柯基|柴犬|泰迪|贵宾|边牧|比熊|博美|拉布拉多|哈士奇|萨摩耶|dog|dogs|puppy|puppies|canine|retriever|retrievers|corgi",
    "金毛": "金毛|golden retriever|golden retrievers",
    "窗光": "窗|晨光|日光|window|sunlight|daylight",
    "居家": "家人|家庭|家居|家中|居家|室内|卧室|沙发|起居室|客厅|厨房|床边|home|indoor|sofa|kitchen",
    "人宠互动": "主人|互动|家人|怀里|女子|抚摸|伸手|环抱|陪伴|owner|family|cuddle",
    "梳毛": "梳|毛发护理|护毛|掉毛|grooming|groom|brushing|brush",
    "喂食": "碗|进食|备餐|冲泡|喂|早餐|晚餐|吃饭|食物|拌粮|食盆|猫粮|狗粮|倒入|feeding|feed|bowl|breakfast|meal",
    "户外": "山|林间|草地|草坪|营地|海边|户外|野餐|露营|岩石|徒步|远足|帐篷|出游|散步|遛|牵引|公园|郊游|出门|outdoor|outdoors|walk|hike|hiking|camping|park",
    "山野": "山|岩石|岩面|林间|徒步|远足|mountain|mountains|hike|hiking",
    "野餐露营": "野餐|露营|营地|帐篷|camp|camping|picnic",
    "草地": "草地|草坪|草丛|草原|grass|lawn",
    "奔跑跳跃": "奔跑|向前跑|跑动|起跳|跳|运动|接球|追逐|衔着|腾空|running|run|jump|jumping|fetch",
    "休息": "趴|躺|卧|熟睡|休息|安睡|睡觉|午睡|sleep|sleeping|rest",
    "嗅闻": "鼻|闻|嗅|sniff|sniffing|nose",
    "俯拍": "俯拍|俯视|俯看|正上方|顶视|平铺|overhead|flat lay|top down",
    "低机位": "仰视|仰拍|底视|低机位|从下方|low angle|from below",
    "微距": "微距|特写|近拍|近距离|鼻尖|近距|macro|close up|closeup",
    "爪部细节": "爪|肉垫|脚垫|接触面|paw|paws",
    "毛发质感": "毛发|梳毛|梳理|腹毛|长毛|fur",
    "镜头互动": "探|直视|嗅|靠近|镜头|面对镜头|伸入",
    "人物尺度": "人物|人像|女子|主人|身影|家人|行人",
    "定格": "瞬间|定格|悬在|冻结|空中|气泡|高速|freeze|action",
    "彩色布景": "彩色|粉色|黄底|粉蓝|紫色|黄台|亮色|橘色|红蓝|色块|波普|色彩|高饱和|colorful|pop",
    "几何构图": "几何|圆拱|拱形|方台|圆台|阶梯|网格|色块|棋盘格|圆形|圆弧|方框|geometric",
    "品牌蓝": "深蓝|蓝色|蓝墙|蓝底|蓝台|蓝调|品牌蓝|blue",
    "静物": "静物|展台|台座|台面|陈列|正面|摆放|斜排|平放|交叉|still life",
    "留白": "留白|简洁|白色背景|白色空间|浅色背景|呼吸|纯色|白底|极简|minimal",
    "材质细节": "粉末|颗粒|食材|勺|撕开|成分|冲泡|powder|ingredient",
    "光影": "光影|阴影|光差|逆光|光线|明暗|投影|斜影|窗影|侧光|硬光|光照|叶影|日影|shadow",
    "层次": "景片|错层|错开|层次|立体|叠|分层|舞台|框|前后景|纵深|高低|通道|layered",
    "植物": "植物|盆栽|蓝晒|枝叶|叶影|树叶|花枝|草木|蕨叶|单枝|多株|叶脉|叠印|botanical|plant|plants|leaves",
    "透光折射": "透明|玻璃|透光|折射|反射|光斑|glass|refraction",
    "廊道": "檐廊|廊|拱门|拱框|拱口|街面|街屋|街区|门前|走廊|五脚基|街头|门边|street|arcade",
    "编织": "编织|藤编|编包|编纹|篮|提耳|网袋|编品|woven|basket",
    "织物": "织物|毯|亚麻|麻织|针织|餐布|帘|fabric",
    "书架": "书架|书墙|书店|书廊|木格|阅读|图书|书房|book|books|bookshelf|bookstore",
    "木质空间": "木架|木柜|木台|木桌|木阶|木书|木格|木凳|木框|wood",
    "节日": "节日|圣诞|春节|生日|节庆|礼物|庆祝|christmas|holiday",
    "趣味动作": "歪头|歪着头|披着|探头|相望|对视|玩具|气泡|仰头|探身|抬头",
    "圆罐": "圆罐|罐体|罐装|两罐|六罐|jar",
    "条包": "条包|条装|小条|撕条|stick|sachet",
    "袋装": "袋装|蓝袋|橘袋|包装袋|立袋|pouch",
    "盒装": "盒装|蓝盒|开盒|纸盒|横盒|box",
}

# Primary and secondary photography cues for all registered Glumoo styles.
STYLE_CUES = {
    1: ("彩色布景", "趣味动作", "镜头互动"),
    2: ("窗光", "居家", "人宠互动"),
    3: ("几何构图", "彩色布景", "静物"),
    4: ("品牌蓝", "静物", "光影", "留白"),
    5: ("户外", "山野", "野餐露营", "奔跑跳跃"),
    6: ("材质细节", "喂食", "微距"),
    7: ("留白", "几何构图", "静物"),
    8: ("人宠互动", "光影", "廊道"),
    9: ("趣味动作", "镜头互动", "彩色布景"),
    10: ("微距", "爪部细节", "嗅闻", "毛发质感", "材质细节"),
    11: ("层次", "微距", "留白", "静物"),
    12: ("低机位", "镜头互动", "层次", "嗅闻"),
    13: ("俯拍", "静物", "几何构图"),
    14: ("奔跑跳跃", "定格", "趣味动作"),
    15: ("节日", "人宠互动", "居家", "彩色布景"),
    16: ("层次", "几何构图", "光影"),
    17: ("植物", "品牌蓝", "留白"),
    18: ("透光折射", "光影", "静物"),
    19: ("低机位", "爪部细节", "透光折射"),
    20: ("廊道", "层次", "光影", "人宠互动"),
    21: ("编织", "织物", "人宠互动"),
    22: ("书架", "木质空间", "层次", "人物尺度"),
}
PETS = {"猫", "狗"}
PACKS = {"盒装", "袋装", "条包", "圆罐"}
PATTERNS = {
    label: re.compile("|".join(r"(?<![a-z])" + term + r"(?![a-z])" if term.isascii() else term
                               for term in words.split("|")))
    for label, words in CUES.items()
}


@lru_cache(maxsize=512)
def cues(text):
    text = text.casefold().replace("-", " ")
    return frozenset(label for label, pattern in PATTERNS.items() if pattern.search(text))


@lru_cache(maxsize=512)
def terms(text):
    # Don't match English by arbitrary two-letter fragments.
    text = text.casefold()
    return set(re.findall("[a-z]{3,}", text)) | set(re.findall(r"(?=([一-鿿]{2}))", text))


# Separate negative instructions from the visual brief before scoring photos.
NEGATIVE = re.compile(
    r"(?:不要|避免|不写|不提|不拍|不展示|不出现|不包含|不需要|不使用|去掉|排除|"
    r"\b(?:no|without|avoid|exclude|do not show)\b)"
    r"[^，。！？；,.!?;\n]*?(?=但|只拍|改为|\bbut\b|[，。！？；,.!?;\n]|$)",
    re.I,
)


@lru_cache(maxsize=512)
def brief_cues(topic):
    positive = NEGATIVE.sub(" ", topic)
    wanted = cues(positive)
    # An explicit main subject wins over a copy constraint about that subject.
    return positive, wanted, cues(topic) - wanted


def score_photo(topic, number, entry):
    positive, subject, excluded = brief_cues(topic)
    brief = STYLE_CUES.get(number, ())
    reason = entry["reason"]
    photo = cues(reason)
    shared = photo & subject
    matches = [tag for tag in brief if tag in photo]
    exact = number in entry["styles"]
    conflict = bool(subject & PETS and photo & PETS and not shared & PETS)
    # A matching technique can be borrowed without importing a different animal.
    score = 50 if exact else 0
    if entry.get("example"):
        score += 55 if exact else -32
    if matches:
        score += (22 if brief[0] in matches else 8) + 4 * (len(matches) - 1)
    score += 27 * len(shared & PETS) - 48 * conflict
    if brief and brief[0] in photo and not exact:
        score += 14
    if shared & PETS and (photo & PETS) - subject:
        score -= 8
    if shared & {"梳毛", "奔跑跳跃", "野餐露营", "喂食", "休息"}:
        score += 9
    if ("俯拍" in brief and "低机位" in photo) or ("低机位" in brief and "俯拍" in photo):
        score -= 30
    score += 12 * len(shared - PETS - PACKS) + 4 * len(shared & PACKS)
    score += 2 * min(5, len(terms(positive) & terms(reason)))
    if photo & excluded:
        score -= 48
    if subject & PACKS and photo & PACKS and not shared & PACKS:
        score -= 6
    labels = sorted(shared & PETS) + sorted(shared - PETS - set(matches)) + matches
    hints = [tag for tag in dict.fromkeys(labels) if tag not in excluded][:4]
    if not hints:
        hints = sorted(photo - PETS - PACKS - excluded)[:2]
    if conflict:
        hints = [tag for tag in hints if tag not in PETS]
    return score, photo, hints, conflict


def ranked_keys(files, metadata, topic, number, selected=(), excluded=()):
    """Greedily prefer new visual details over near-identical sequences."""
    blocked = set(selected) | set(excluded)
    groups = {metadata[k]["group"] for k in blocked if k in metadata}
    counts = Counter(tag for k in selected if k in metadata for tag in cues(metadata[k]["reason"]))
    _, wanted, _ = brief_cues(topic)
    options = {}
    for key in files:
        entry = metadata.get(key)
        if not entry or key in blocked or entry["group"] in groups:
            continue
        score, photo, hints, conflict = score_photo(topic, number, entry)
        tie = hashlib.sha256((topic + str(number) + key).encode()).digest()
        variety = photo - PETS - PACKS - set(STYLE_CUES.get(number, ())) - wanted
        options[key] = (score, tie, variety, hints, conflict)
    # A rare angle or setting should still anchor most of a set when the
    # requested animal is underrepresented in that style.
    anchors = sum(number in metadata[k]["styles"] for k in selected if k in metadata)
    while options:
        def priority(key):
            score, tie, variety, _, conflict = options[key]
            anchor = number in metadata[key]["styles"]
            anchor_limit = 3 if conflict else 4
            return (anchor and anchors < anchor_limit, score - sum(min(3, counts[t]) * 2 for t in variety), tie)
        winner = max(options, key=priority)
        _, _, variety, hints, conflict = options.pop(winner)
        counts.update(variety)
        group = metadata[winner]["group"]
        anchors += int(number in metadata[winner]["styles"])
        options = {k: v for k, v in options.items() if metadata[k]["group"] != group}
        yield winner, hints, conflict
