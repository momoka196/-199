#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
outfit_extractor.py
===================
从《可爱》PromptStudio 备份适配包（.zip）或本地项目目录中提取服装词与服装预设，
沉淀为独立可检索的服装预设库，并严格执行两大隔离原则：

1. 内置体型段严格隔离：
   - 仅解析 `src/data/presets.ts` 中的 `OUTFIT_PRESETS` 与 `预设全表.md` 中的服装表，
     绝不读取、打印、拼接或导出 `SHARED_BODY_TYPE_STRING` / `bodyType`。
   - 对所有提取的服装词自动执行体型/骨架/年龄词清洗，确保不向正负向注入任何体型或年龄词。
2. 私密区严格隔离：
   - 扫描 `合集/` 时自动跳过 `0 bytes` 空文件与 `.crswap` 临时文件。
   - `合集/_私密区`（及 `isPrivate=true`）提取的服装预设单独存入 `private_outfit_presets.json`，
     与常规公共预设 `outfit_presets.json` 彻底隔离，默认检索与下拉列表中不混入私密区内容。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def get_runtime_base_dir() -> Path:
    """兼容 PyInstaller 打包后的 .exe 运行路径与源码直接运行路径。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_RUNTIME_DIR = get_runtime_base_dir()
DEFAULT_OUTFIT_PRESETS_PATH = BASE_RUNTIME_DIR / "outfit_presets.json"
DEFAULT_PRIVATE_OUTFIT_PRESETS_PATH = BASE_RUNTIME_DIR / "private_outfit_presets.json"

# 与 flex_demand_coach.py 保持一致的禁止新增体型/骨架/年龄词正则
FORBIDDEN_BODY_AGE_PATTERNS: List[Tuple[str, str]] = [
    (
        r"\b(petite|loli|lolicon|shota|child|childlike proportions|toddler|toddlercon|toddling|baby|infant|kid|young girl|little girl|teen|teenager|mature|milf|adult woman|elderly|old woman|pedo)\b",
        "禁止新增年龄/幼态/成熟度词",
    ),
    (
        r"\b(slim|slender|skinny|thin|anorexic|emaciated|chubby|plump|fat|obese|curvy|voluptuous|hourglass|thick(?!\s+(?:ponytail|hair|bangs|side-swept|eyebrows|eyelashes|braid|twintails|locks))|thicc|wide hips|narrow waist|big butt|large ass|thigh gap|small body)\b",
        "禁止新增体型胖瘦/腰臀比词",
    ),
    (
        r"\b(flat chest|small breasts|medium breasts|large breasts|huge breasts|gigantic breasts|chest size|busty|boobs|cleavage)\b",
        "禁止新增胸围/体型词",
    ),
    (
        r"\b(tall|short stature|short legs|stubby legs|long legs|leggy|long torso|short torso|long neck|broad shoulders|narrow shoulders|small frame|delicate frame|bone structure|muscular|abs|toned|athletic build|stocky|lanky|boyish|androgynous)\b",
        "禁止新增身高/骨架/比例词",
    ),
]

EXTRA_FACE_BODY_FILTER_RE = re.compile(
    r"\b(round face|soft jawline|fuller cheeks|small chin|bodytype|body_type)\b",
    re.IGNORECASE,
)

# 提取合集卡片服装词的正向白名单关键词与排除词
CLOTHING_LEXICON_RE = re.compile(
    r"\b("
    r"shirt|blouse|cardigan|sweater|knit|hoodie|sweatshirt|jacket|coat|trench|blazer|cape|capelet|smock|vest|"
    r"skirt|pleated|dress|sundress|nightdress|pinafore|jumper|lolita|uniform|sailor|maid|miko|yukata|kimono|hakama|jinbei|swimsuit|bikini|leotard|bodysuit|"
    r"camisole|tank top|t-shirt|tee|collar|neckerchief|necktie|bow tie|ribbon tie|neck ribbon|scarf|apron|obi|"
    r"socks|thighhighs|thigh-high|over-knee|knee socks|knee-high|stockings|pantyhose|tights|tabi|loose socks|"
    r"shoes|loafers|boots|mary janes|sandals|geta|zori|sneakers|crocs|uwabaki|barefoot|"
    r"beret|witch hat|straw boater hat|tulip hat|headdress|nurse cap|kindergarten cap|safety cap|randoseru|backpack|messenger bag|shoulder bag|drawstring bag|"
    r"off shoulder|off-shoulder|spaghetti strap|puffy sleeves|puff sleeves|puff short sleeves|extra-long sleeves|sleeves past wrists|detached sleeves|short sleeves|long sleeves|ribbed cuffs|frilled cuffs|"
    r"frilled|ruffled|lace trim|cable knit|bear patch|buruma|shorts|pajama|raincoat|nightgown|lingerie|underwear|panties|bra|petticoat|garters?|choker|wrist accessories|"
    r"fully clothed|clothes on|ribbon"
    r")\b",
    re.IGNORECASE,
)

NON_CLOTHING_TAG_RE = re.compile(
    r"\b("
    r"hair|bangs|twintails|ponytail|braid|sidelocks|eyes|eyelashes|tareme|ears|horns|halo|wings|tail|"
    r"skin|flesh tone|complexion|face|cheeks|chin|jawline|blush|lips|gaze|smile|"
    r"body|breasts|chest|waist|petite|stature|legs|loli|lolicon|toddler|toddlercon|toddling|pedo|child|shoulders|collarbone|"
    r"bedroom|classroom|bedsheet|pillow|curtains|wooden floor|desk|chalkboard|background|lighting|ambient|depth of field|"
    r"absurdres|masterpiece|best quality|very aesthetic|detailed face|beautiful face|detailed eyes|white balance|color-accurate|"
    r"solo|1girl|standing|sitting|kneeling|lying|bending|looking at|front view|wide shot|medium shot|from waist up|close-up|full body"
    r")\b",
    re.IGNORECASE,
)

# 用于把英文服装词自动归纳为中文检索关键词与可读摘要
GARMENT_ZH_HINTS: List[Tuple[str, str]] = [
    ("sailor", "水手服"),
    ("cardigan", "开衫"),
    ("cable knit", "麻花毛衣"),
    ("sweater", "毛衣"),
    ("knit", "针织"),
    ("hoodie", "连帽卫衣"),
    ("sweatshirt", "卫衣"),
    ("blazer", "西装制服"),
    ("trench", "风衣"),
    ("duffle coat", "牛角扣大衣"),
    ("jacket", "夹克"),
    ("cape", "斗篷"),
    ("pinafore", "背带裙"),
    ("suspender", "背带裙"),
    ("maid", "女仆装"),
    ("lolita", "洛丽塔"),
    ("miko", "巫女服"),
    ("yukata", "浴衣"),
    ("hakama", "袴装"),
    ("jinbei", "甚平"),
    ("kindergarten", "幼儿园园服"),
    ("elementary school", "JS小学生校服"),
    ("school uniform", "JK校服"),
    ("gym shirt", "体操服"),
    ("nurse", "护士服"),
    ("witch", "魔女装"),
    ("idol", "偶像打歌服"),
    ("bikini", "比基尼"),
    ("swimsuit", "泳衣"),
    ("raincoat", "雨衣"),
    ("pajama", "睡衣"),
    ("nightdress", "睡裙"),
    ("sundress", "连衣裙"),
    ("dress", "连衣裙"),
    ("camisole", "吊带"),
    ("off shoulder", "露肩"),
    ("off-shoulder", "露肩"),
    ("t-shirt", "T恤"),
    ("shirt", "衬衫"),
    ("blouse", "衬衫"),
    ("pleated skirt", "百褶裙"),
    ("skirt", "半身裙"),
    ("thighhighs", "过膝袜"),
    ("thigh high", "过膝袜"),
    ("thigh-high", "过膝袜"),
    ("pantyhose", "连裤袜/丝袜"),
    ("tights", "打底裤袜"),
    ("loose socks", "泡泡袜"),
    ("loafers", "乐福鞋"),
    ("mary janes", "玛丽珍鞋"),
    ("boots", "靴子"),
    ("sandals", "凉鞋"),
    ("beret", "贝雷帽"),
    ("randoseru", "小学生硬壳书包"),
    ("lingerie", "内衣"),
    ("panties", "内裤"),
    ("bra", "文胸"),
]


# ==============================================================================
# 内置《可爱》备份包官方公共服装预设种子（56 条，来自 src/data/presets.ts，零体型词/零私密区）
# ==============================================================================

BUILTIN_BACKUP_OUTFITS: List[Dict[str, Any]] = [
    {"id": "outfit-doc-pinafore", "name": "文档标准校服背带裙", "style": "标准 · 四人共用", "default_weight": 1.0, "outfit_layer": "(white collared shirt:1.6), (red ribbon:1.5), (bow tie:1.3), (dark gray pinafore dress:1.6), (jumper skirt:1.5), (button front dress:1.4), (frilled skirt hem:1.3), (white socks:1.5), (brown loafers:1.4), (fully clothed:1.2), (clothes on:1.2)"},
    {"id": "outfit-school-gray-cardigan", "name": "校服 · 深灰开衫", "style": "学生 · 秋冬 · 针织", "default_weight": 1.5, "outfit_layer": "dark gray cardigan, white collared shirt, black necktie, black pleated skirt, black thigh high socks, black loafers"},
    {"id": "outfit-school-beige-cardigan", "name": "校服 · 米色开衫", "style": "学生 · 温柔 · 针织", "default_weight": 1.5, "outfit_layer": "beige cardigan, cream cardigan, red neck ribbon, navy blue pleated skirt, white thigh high socks, brown loafers"},
    {"id": "outfit-school-blue-sweater", "name": "校服 · 浅蓝麻花毛衣", "style": "学生 · 软萌 · 小熊贴布", "default_weight": 1.5, "outfit_layer": "light blue sweater, cable knit sweater, round neck sweater, small bear patch, beige pleated skirt, white thigh high socks, brown loafers"},
    {"id": "outfit-school-gray-pinafore", "name": "校服 · 灰背带裙", "style": "学生 · 经典 · 定稿款", "default_weight": 1.5, "outfit_layer": "white collared shirt, red ribbon, bow tie, dark gray pinafore dress, jumper skirt, button front dress, frilled skirt hem, white socks, brown loafers"},
    {"id": "outfit-jk-sailor-short", "name": "短袖 JK 水手服", "style": "学生 · 夏日 · 水手领", "default_weight": 1.5, "outfit_layer": "japanese school uniform, sailor uniform, navy blue sailor collar, white short sleeve shirt, red neck ribbon, navy blue pleated skirt"},
    {"id": "outfit-jk-gray-cardigan", "name": "浅灰开衫 JK", "style": "学生 · 长袖 · 盖手", "default_weight": 1.5, "outfit_layer": "gray cardigan, dark gray cardigan, button front cardigan, ribbed cuffs, long sleeves, sleeves past wrists, hands hidden in sleeves, white collared shirt, burgundy ribbon bow"},
    {"id": "outfit-strawberry-lolita", "name": "草莓奶油洛丽塔", "style": "甜美 · 荷叶边 · 印花", "default_weight": 1.5, "outfit_layer": "pink and white lolita dress, strawberry print, frilled white apron, puff sleeves, pink ribbons, white frilled socks, red mary janes"},
    {"id": "outfit-maid-classic", "name": "经典女仆装", "style": "制服 · 荷叶边 · 黑白", "default_weight": 1.5, "outfit_layer": "maid outfit, black and white maid dress, white sailor collar, large red bow on chest, white apron, black layered frilled skirt, white frilled headdress, puff short sleeves, white frilled cuffs, black sleeves, white thighhighs, black mary janes"},
    {"id": "outfit-off-shoulder-black-sweater", "name": "露肩黑毛衣 + 黑百褶裙", "style": "秋日 · 露肩 · 黑白配", "default_weight": 1.5, "outfit_layer": "off shoulder black sweater, ribbed knit sweater, black pleated skirt, white thigh high socks"},
    {"id": "outfit-off-shoulder-pink-sweater", "name": "露肩粉毛衣 + 黑百褶裙", "style": "秋日 · 露肩 · 粉黑配", "default_weight": 1.5, "outfit_layer": "off shoulder pink sweater, ribbed knit sweater, black pleated skirt, pink and white striped thigh high socks"},
    {"id": "outfit-white-shirt-black-cardigan", "name": "白衬衫 + 黑开衫", "style": "简约 · 日常 · 学院", "default_weight": 1.5, "outfit_layer": "white collared shirt, black cardigan, long sleeves, black pleated skirt, white thigh high socks"},
    {"id": "outfit-gray-tshirt-camisole", "name": "灰色滑肩 T 恤 + 黑吊带", "style": "居家 · 滑肩 · 慵懒", "default_weight": 1.5, "outfit_layer": "gray oversized t-shirt, off shoulder, one sleeve slipped off shoulder, black camisole underneath, spaghetti strap, exposed shoulder, black pantyhose, black loafers"},
    {"id": "outfit-black-sweatshirt", "name": "深色卫衣全身", "style": "慵懒 · 居家 · 宽大", "default_weight": 1.5, "outfit_layer": "oversized black sweatshirt, long sleeves, black pantyhose, black loafers"},
    {"id": "outfit-autumn-trench-red-scarf", "name": "秋日风衣 + 红围巾", "style": "秋日 · 保暖 · 英伦", "default_weight": 1.5, "outfit_layer": "brown trench coat, double breasted coat, red scarf, black plaid skirt, black tights, brown boots, fur trimmed boots"},
    {"id": "outfit-black-hoodie-street", "name": "黑连帽衫 + 黑荷叶裙", "style": "街头 · 黑系 · 棕靴", "default_weight": 1.6, "outfit_layer": "black hoodie, oversized hoodie, dark gray hoodie, drawstring hoodie, high collar hoodie, black frilled skirt, white lace trim, black pantyhose, black tights, brown ankle boots, lace-up boots, brown leather messenger bag, shoulder bag"},
    {"id": "outfit-pink-offshoulder-dress", "name": "伊 · 粉荷叶边露肩连衣裙", "style": "甜美 · 露肩 · 光脚", "default_weight": 1.5, "outfit_layer": "pink dress, frilled dress, off-shoulder dress, short puffy sleeves, pink frills, pleated skirt, bare shoulders, barefoot, hair without hairbow"},
    {"id": "outfit-bat-pajamas", "name": "小蝙蝠毛绒睡衣", "style": "软糯 · 居家感", "default_weight": 1.4, "outfit_layer": "oversized pastel lavender fleece pajama, sleeves past wrists, ribbon cuffs, fluffy white socks"},
    {"id": "outfit-yellow-raincoat", "name": "晴天鹅黄小雨衣", "style": "清新 · 元气感 · 雨天", "default_weight": 1.4, "outfit_layer": "pastel yellow raincoat, translucent hood trim, white pleated skirt, yellow rain boots"},
    {"id": "outfit-swimsuit-blue-onepiece", "name": "浅蓝连体泳衣", "style": "清透 · 泳池", "default_weight": 1.4, "outfit_layer": "light blue one-piece swimsuit, camisole, short shorts style, barefoot"},
    {"id": "outfit-swimsuit-pink-frill", "name": "粉荷叶边泳装", "style": "夏日 · 荷叶边 · 海边", "default_weight": 1.5, "outfit_layer": "pink swimsuit, frilled swimsuit, ruffled swimsuit top, frilled swimsuit bottom, clear shoulder bag, yellow crocs"},
    {"id": "outfit-starry-tea-dress", "name": "星夜缎带洋装", "style": "梦幻 · 童话风", "default_weight": 1.4, "outfit_layer": "sky blue and white fairytale dress, star embroidery, layered tulle skirt, white lace ankle socks, pastel blue shoes"},
    {"id": "outfit-sailor-summer", "name": "薄荷冰沙水手服", "style": "清爽 · 校园感", "default_weight": 1.4, "outfit_layer": "white and mint green sailor uniform, pleated mini skirt, pastel neckerchief, white knee socks, loafers"},
    {"id": "outfit-bunny-hoodie", "name": "奶黄兔耳连帽卫衣", "style": "软萌 · 宽松萌袖", "default_weight": 1.4, "outfit_layer": "oversized pastel cream bunny ear hoodie, hood down, extra-long sleeves, white pleated mini skirt, pastel striped socks"},
    {"id": "outfit-peach-yukata", "name": "蜜桃草莓祭典浴衣", "style": "和风 · 甜蜜", "default_weight": 1.4, "outfit_layer": "pastel peach pink yukata, strawberry pattern, big cream obi ribbon bow, wooden geta sandals"},
    {"id": "outfit-gothic-lolita", "name": "黑紫哥特洛丽塔", "style": "哥特 · 蕾丝 · 华丽", "default_weight": 1.5, "outfit_layer": "black gothic lolita dress, purple ribbons, white lace collar, tiered ruffled skirt, black thighhighs, black mary janes"},
    {"id": "outfit-idol-stage", "name": "舞台偶像打歌服", "style": "闪耀 · 演出 · 甜美", "default_weight": 1.5, "outfit_layer": "pastel pink and white idol dress, pleated skirt, waist ribbon, ruffled cuffs, frilled wrist accessories, thighhighs, white ankle boots"},
    {"id": "outfit-miko-shrine", "name": "神社传统巫女服", "style": "和风 · 神社 · 清雅", "default_weight": 1.5, "outfit_layer": "miko attire, white kimono top, wide red hakama skirt, white tabi socks, red zori sandals"},
    {"id": "outfit-winter-duffle", "name": "冬日牛角扣大衣", "style": "冬日 · 保暖 · 学院", "default_weight": 1.5, "outfit_layer": "camel duffle coat, toggle coat, plaid scarf, black pleated skirt, black tights, brown winter boots"},
    {"id": "outfit-gym-bloomers", "name": "日系校园体操服", "style": "运动 · 校园 · 经典", "default_weight": 1.5, "outfit_layer": "white short-sleeve gym shirt, navy blue track collar, navy buruma shorts, white crew socks, indoor sneakers"},
    {"id": "outfit-nurse-cute", "name": "粉白萌系护士服", "style": "制服 · 软萌 · 护理", "default_weight": 1.5, "outfit_layer": "pastel pink nurse uniform, white nurse cap, white apron, heart badge, white stockings, white shoes"},
    {"id": "outfit-witch-halloween", "name": "小魔女斗篷洋装", "style": "奇幻 · 斗篷 · 尖顶帽", "default_weight": 1.5, "outfit_layer": "black and orange witch dress, pointed witch hat, short capelet, striped thighhighs, buckled ankle boots"},
    {"id": "outfit-beret-painter", "name": "贝雷帽学院背带裙", "style": "文艺 · 秋日 · 复古", "default_weight": 1.5, "outfit_layer": "beige beret, white blouse, brown suspender skirt, plaid ribbon tie, white knee-high socks, brown leather shoes"},
    {"id": "outfit-sporty-tracksuit", "name": "元气蓝白运动夹克", "style": "活力 · 运动 · 百褶裙", "default_weight": 1.4, "outfit_layer": "pastel blue and white track jacket, zipper open, white pleated tennis skirt, white crew socks, white sneakers"},
    {"id": "outfit-summer-sundress", "name": "纯白森系蕾丝连衣裙", "style": "森系 · 清爽 · 夏日", "default_weight": 1.4, "outfit_layer": "white cotton sundress, lace trim, peter pan collar, straw boater hat, white ankle socks, brown sandals"},
    {"id": "outfit-frilled-maid-apron", "name": "荷叶边蕾丝女仆围裙", "style": "甜美 · 荷叶边 · 围裙", "default_weight": 1.5, "outfit_layer": "frilled maid apron, pastel blue short-sleeve dress, white ruffled collar, waist ribbon bow, white thighhighs, black mary janes"},
    {"id": "outfit-oversized-hoodie", "name": "男友风宽大萌袖卫衣", "style": "居家 · 慵懒 · 萌袖", "default_weight": 1.5, "outfit_layer": "oversized hoodie, sleeves past wrists, drawstring hood down, pleated mini skirt, thighhighs, white sneakers"},
    {"id": "outfit-sweet-tea-party", "name": "奶油茶会蕾丝洋装", "style": "甜美 · 茶会 · 洛丽塔", "default_weight": 1.5, "outfit_layer": "cream tea party lolita dress, tiered lace skirt, satin waist bow, pearl trim, white ruffled ankle socks, pastel mary janes"},
    {"id": "outfit-pastel-cardigan-beret", "name": "香芋紫开衫贝雷帽", "style": "学院 · 日常 · 温柔", "default_weight": 1.4, "outfit_layer": "pastel lilac knit cardigan, white collared blouse, plaid pleated skirt, matching beret, white crew socks, brown loafers"},
    {"id": "outfit-ribbon-sailor-cardigan", "name": "丝带针织水手百褶裙", "style": "校园 · 甜美 · 日常", "default_weight": 1.4, "outfit_layer": "cream knit vest, white sailor shirt, pastel pink neck ribbon, pleated skirt, white knee-high socks, brown loafers"},
    {"id": "outfit-jp-kindergarten-blue", "name": "日式幼儿园 · 天蓝罩衣园服", "style": "幼儿园 · 黄色通园帽 · 经典", "default_weight": 1.5, "outfit_layer": "japanese kindergarten uniform, pastel blue smock top, peter pan collar, yellow kindergarten cap, yellow shoulder strap bag, white pleated skirt, white crew socks, indoor white uwabaki shoes"},
    {"id": "outfit-jp-kindergarten-pink", "name": "日式幼儿园 · 蜜桃粉罩衣", "style": "幼儿园 · 名牌徽章 · 软萌", "default_weight": 1.5, "outfit_layer": "japanese kindergarten uniform, pastel pink smock, white rounded collar, name badge on chest, plaid pleated skirt, white ruffled ankle socks, yellow uwabaki shoes"},
    {"id": "outfit-jp-kindergarten-check", "name": "日式幼儿园 · 格纹背带园服", "style": "幼儿园 · 小黄郁金香帽 · 清纯", "default_weight": 1.5, "outfit_layer": "japanese kindergarten uniform, white short-sleeve blouse, navy gingham pinafore dress, yellow tulip hat, white knee socks, brown mary janes"},
    {"id": "outfit-js-randoseru-cardigan", "name": "日式 JS · 开衫格纹裙 + 硬壳书包", "style": "JS 小学生 · 校园 · 通学日常", "default_weight": 1.5, "outfit_layer": "japanese elementary school uniform, cream knit cardigan, white blouse, red neck ribbon, plaid pleated skirt, pastel pink randoseru backpack, white crew socks, brown loafers"},
    {"id": "outfit-js-sailor-dress", "name": "日式 JS · 藏青水手连衣裙", "style": "JS 小学生 · 水手领 · 学院", "default_weight": 1.5, "outfit_layer": "japanese elementary school uniform, navy blue sailor dress, white sailor collar with double stripes, red bow tie, white ankle socks, black mary janes"},
    {"id": "outfit-js-suspender-skirt", "name": "日式 JS · 白衬衫藏青背带裙", "style": "JS 小学生 · 小黄校帽 · 经典", "default_weight": 1.5, "outfit_layer": "japanese elementary school uniform, white collared shirt, navy blue suspender pleated skirt, yellow school safety cap, red randoseru backpack, white knee socks, white sneakers"},
    {"id": "outfit-js-winter-cape", "name": "日式 JS · 冬日藏青短斗篷校服", "style": "JS 小学生 · 秋冬 · 学院格纹", "default_weight": 1.5, "outfit_layer": "japanese elementary school uniform, navy wool capelet, white peter pan collar blouse, red neck ribbon, red plaid skirt, black tights, brown ankle boots"},
    {"id": "outfit-jk-blazer-plaid", "name": "正统 JK · 藏青西装红格裙", "style": "JK · 西装制服 · 学院经典", "default_weight": 1.5, "outfit_layer": "japanese school uniform, navy blue blazer, white collared shirt, red striped neck ribbon, red plaid pleated mini skirt, black knee-high socks, brown loafers"},
    {"id": "outfit-jk-sailor-long-black", "name": "经典 JK · 黑长袖水手服", "style": "JK · 关东襟 · 红领巾", "default_weight": 1.5, "outfit_layer": "japanese school uniform, sailor uniform, black long-sleeve sailor shirt, white sailor collar stripes, red neckerchief, black pleated skirt, white socks, black loafers"},
    {"id": "outfit-jk-sailor-summer-light", "name": "夏日 JK · 天蓝短袖水手服", "style": "JK · 清爽夏日 · 水手领", "default_weight": 1.5, "outfit_layer": "japanese school uniform, sailor uniform, white short-sleeve blouse, sky blue sailor collar, white bow ribbon, sky blue pleated skirt, white crew socks, brown loafers"},
    {"id": "outfit-jk-camel-sweater-vest", "name": "日系 JK · 焦糖针织背心制服", "style": "JK · 针织马甲 · 秋日校园", "default_weight": 1.5, "outfit_layer": "japanese school uniform, camel knit sweater vest, white collared shirt, navy neck ribbon, brown plaid pleated skirt, white loose socks, brown loafers"},
    {"id": "outfit-jk-cream-blazer", "name": "大小姐 JK · 奶白金扣西装制服", "style": "JK · 贵族学院 · 奶白西装", "default_weight": 1.5, "outfit_layer": "japanese school uniform, cream blazer with gold buttons, white blouse, burgundy bow ribbon, burgundy plaid pleated skirt, black thigh-high socks, brown loafers"},
    {"id": "outfit-jk-loose-socks-gal", "name": "日系 JK · 宽松米色开衫泡泡袜", "style": "JK · 放学日常 · 针织开衫", "default_weight": 1.5, "outfit_layer": "japanese school uniform, oversized beige cardigan, white collared shirt, navy blue necktie, plaid mini skirt, white loose socks, brown loafers"},
    {"id": "outfit-jp-kyudo-hakama", "name": "日式校园 · 弓道部和服袴装", "style": "校园社团 · 弓道 · 和风", "default_weight": 1.5, "outfit_layer": "japanese school club uniform, kyudo attire, white kimono top, navy blue hakama skirt, white tabi socks, archery glove"},
    {"id": "outfit-jp-taisho-roman", "name": "日式大正浪漫女学生袴装", "style": "和风 · 复古学院 · 短靴", "default_weight": 1.5, "outfit_layer": "japanese school taisho roman outfit, pastel pink floral kimono top, burgundy hakama skirt, lace-up brown ankle boots"},
    {"id": "outfit-jp-summer-festival-jinbei", "name": "日式夏日绵麻甚平", "style": "和风 · 夏日居家 · 日常", "default_weight": 1.4, "outfit_layer": "japanese traditional jinbei, pastel blue cotton kimono-style top with tie strings, matching short shorts, barefoot"},
]


# ==============================================================================
# 标签清洗、关键词生成与各数据源解析器
# ==============================================================================

def _split_tags(text: str) -> List[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def _strip_weight(tag: str) -> str:
    t = tag.strip()
    while t.startswith("(") and t.endswith(")"):
        t = t[1:-1].strip()
    t = re.sub(r":\s*[0-9]+(?:\.[0-9]+)?$", "", t).strip()
    return t.lower()


def _deduplicate_tags(tags: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for t in tags:
        clean = t.strip()
        if not clean:
            continue
        core = _strip_weight(clean)
        if core and core not in seen:
            seen.add(core)
            out.append(clean)
    return out


def is_forbidden_body_or_age_tag(tag: str) -> bool:
    core = _strip_weight(tag)
    if not core:
        return False
    for pat, _desc in FORBIDDEN_BODY_AGE_PATTERNS:
        if re.search(pat, core, flags=re.IGNORECASE):
            return True
    return bool(EXTRA_FACE_BODY_FILTER_RE.search(core))


def sanitize_clothing_tags(tags: Sequence[str]) -> List[str]:
    """确保服装词绝对不包含任何体型/骨架/年龄词或非服装噪声。"""
    cleaned: List[str] = []
    for t in tags:
        if is_forbidden_body_or_age_tag(t):
            continue
        cleaned.append(t.strip())
    return _deduplicate_tags(cleaned)


def extract_clothing_tags_from_prompt(prompt_text: str) -> List[str]:
    """从卡片或工作流正向提示词中提取纯服装/鞋袜/配饰词（严格剔除角色外貌、体型与姿态背景词）。"""
    out: List[str] = []
    for raw in _split_tags(prompt_text):
        if is_forbidden_body_or_age_tag(raw):
            continue
        core = _strip_weight(raw)
        if not core or NON_CLOTHING_TAG_RE.search(core):
            continue
        if CLOTHING_LEXICON_RE.search(core):
            out.append(raw)
    return sanitize_clothing_tags(out)


def extract_positive_from_workflow_json(wf_obj: Any) -> str:
    """从 ComfyUI .workflow.json（API/prompt 字典）定位 KSampler positive 对应的文本节点。"""
    if not isinstance(wf_obj, dict):
        return ""
    pos_node_id: Optional[str] = None
    for _nid, node in wf_obj.items():
        if not isinstance(node, dict):
            continue
        ctype = str(node.get("class_type", ""))
        if "KSampler" in ctype or "SamplerCustom" in ctype:
            pos_link = (node.get("inputs") or {}).get("positive")
            if isinstance(pos_link, list) and pos_link:
                pos_node_id = str(pos_link[0])
                break
    if pos_node_id and isinstance(wf_obj.get(pos_node_id), dict):
        txt = (wf_obj[pos_node_id].get("inputs") or {}).get("text", "")
        if isinstance(txt, str) and txt.strip():
            return txt

    # 兜底：若工作流结构不同，挑选不含负向质量词的最长 CLIPTextEncode
    candidates: List[str] = []
    for _nid, node in wf_obj.items():
        if not isinstance(node, dict):
            continue
        if node.get("class_type") == "CLIPTextEncode":
            txt = (node.get("inputs") or {}).get("text", "")
            if isinstance(txt, str) and txt.strip():
                low = txt.lower()
                if "worst quality" not in low and "bad anatomy" not in low:
                    candidates.append(txt)
    candidates.sort(key=len, reverse=True)
    return candidates[0] if candidates else ""


def build_keywords_for_outfit(
    oid: str,
    name: str,
    style: str,
    outfit_layer: str,
    extra_tags: Sequence[str] = (),
) -> List[str]:
    kws: List[str] = []
    for chunk in [oid, name, style, *extra_tags]:
        for part in re.split(r"[·/|,\s+]+", str(chunk)):
            p = part.strip()
            if len(p) >= 2:
                kws.append(p)
    low_layer = outfit_layer.lower()
    for en_pat, zh_kw in GARMENT_ZH_HINTS:
        if en_pat in low_layer:
            kws.append(zh_kw)
    for t in _split_tags(outfit_layer):
        core = _strip_weight(t)
        if core and core not in ("fully clothed", "clothes on"):
            kws.append(core)
    seen = set()
    uniq: List[str] = []
    for k in kws:
        kl = k.lower()
        if kl not in seen:
            seen.add(kl)
            uniq.append(k)
    return uniq


def summarize_clothing_zh(tags: Sequence[str], fallback_title: str = "") -> str:
    joined = " , ".join(_strip_weight(t) for t in tags)
    zh_hits: List[str] = []
    for en_pat, zh_label in GARMENT_ZH_HINTS:
        if en_pat in joined and zh_label not in zh_hits:
            zh_hits.append(zh_label)
        if len(zh_hits) >= 4:
            break
    if zh_hits:
        prefix = " + ".join(zh_hits[:3])
        return f"{prefix}（{fallback_title}）" if fallback_title else prefix
    return fallback_title or "合集提取服装"


def parse_presets_ts_outfits(ts_text: str) -> List[Dict[str, Any]]:
    """
    严格只抽取 `src/data/presets.ts` 中的 `OUTFIT_PRESETS` 块，
    绝不触碰或读取 `SHARED_BODY_TYPE_STRING` 或 `CHARACTERS` 中的 `bodyType`。
    """
    m = re.search(r"export\s+const\s+OUTFIT_PRESETS\s*:[^=]*=\s*(\[.*?\n\]);", ts_text, flags=re.S)
    if not m:
        return []
    block = m.group(1)
    items = re.findall(r"\{(.*?)\}", block, flags=re.S)
    out: List[Dict[str, Any]] = []
    for raw in items:
        id_m = re.search(r"id\s*:\s*['\"]([^'\"]+)['\"]", raw)
        zh_m = re.search(r"zhName\s*:\s*['\"]([^'\"]+)['\"]", raw)
        vibe_m = re.search(r"vibe\s*:\s*['\"]([^'\"]+)['\"]", raw)
        tags_m = re.search(r"tags\s*:\s*['\"]([^'\"]+)['\"]", raw)
        w_m = re.search(r"defaultWeight\s*:\s*([0-9]+(?:\.[0-9]+)?)", raw)
        if not id_m or not tags_m:
            continue
        oid = id_m.group(1).strip()
        zh_name = zh_m.group(1).strip() if zh_m else oid
        vibe = vibe_m.group(1).strip() if vibe_m else "预设服装"
        weight = float(w_m.group(1)) if w_m else 1.5
        clean_tags = sanitize_clothing_tags(_split_tags(tags_m.group(1)))
        if not clean_tags:
            continue
        outfit_layer = ", ".join(clean_tags)
        out.append(
            {
                "id": oid,
                "name": zh_name,
                "style": vibe,
                "default_weight": weight,
                "outfit_layer": outfit_layer,
                "keywords": build_keywords_for_outfit(oid, zh_name, vibe, outfit_layer),
                "source": "src/data/presets.ts",
                "is_private": False,
            }
        )
    return out


def parse_presets_md_outfits(md_text: str) -> List[Dict[str, Any]]:
    """
    严格只解析 `预设全表.md` 中的 `### 衣服 OUTFIT_PRESETS` 段落，
    显式跳过 `### 体型内置串 SHARED_BODY_TYPE_STRING`。
    """
    m = re.search(r"###\s*衣服\s*OUTFIT_PRESETS[^\n]*\n(.*?)(?=\n###\s|\Z)", md_text, flags=re.S)
    if not m:
        return []
    out: List[Dict[str, Any]] = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line.startswith("|") or line.startswith("| id") or line.startswith("|---"):
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) < 4:
            continue
        oid = cols[0].strip("` ").strip()
        zh_name = cols[1].strip()
        vibe = cols[2].strip()
        tags_raw = cols[3].strip()
        weight = 1.5
        if len(cols) >= 5:
            try:
                weight = float(cols[4].strip())
            except ValueError:
                weight = 1.5
        if not oid or not tags_raw:
            continue
        clean_tags = sanitize_clothing_tags(_split_tags(tags_raw))
        if not clean_tags:
            continue
        outfit_layer = ", ".join(clean_tags)
        out.append(
            {
                "id": oid,
                "name": zh_name,
                "style": vibe,
                "default_weight": weight,
                "outfit_layer": outfit_layer,
                "keywords": build_keywords_for_outfit(oid, zh_name, vibe, outfit_layer),
                "source": "预设全表.md",
                "is_private": False,
            }
        )
    return out


def _normalize_outfit_signature(outfit_layer: str) -> Tuple[str, ...]:
    cores = sorted(
        {
            _strip_weight(t)
            for t in _split_tags(outfit_layer)
            if _strip_weight(t) not in ("", "fully clothed", "clothes on")
        }
    )
    return tuple(cores)


def _slugify_card_id(prefix: str, raw_title: str, index: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw_title.lower()).strip("-")
    slug = re.sub(r"-+", "-", slug)[:36].strip("-")
    if not slug:
        slug = f"item-{index:03d}"
    return f"{prefix}-{slug}"


# ==============================================================================
# 统一提取入口（支持 .zip 压缩包 与 本地项目目录）
# ==============================================================================

def extract_outfits_from_source(source_path: Path) -> Dict[str, Any]:
    """
    从 `可爱项目-备份适配包.zip` 或解压后的 `可爱` 项目目录提取全部服装预设：
    - 跳过 0 bytes 空文件与 .crswap 临时文件
    - 解析 src/data/presets.ts 与 预设全表.md
    - 扫描 合集/ 的 .card.json 与无卡兜底的 .workflow.json
    - 将 合集/_私密区（或 isPrivate=true）严格隔离到 private_outfits，其余存入 public_outfits
    """
    src = Path(source_path)
    if not src.exists():
        raise FileNotFoundError(f"未找到备份包或项目目录: {src}")

    stats = {
        "source_path": str(src),
        "skipped_zero_byte": 0,
        "skipped_crswap": 0,
        "parsed_presets_ts": 0,
        "parsed_presets_md": 0,
        "scanned_public_cards": 0,
        "scanned_private_cards": 0,
        "scanned_public_workflows": 0,
        "scanned_private_workflows": 0,
    }

    presets_ts_text: Optional[str] = None
    presets_md_text: Optional[str] = None
    collection_files: List[Tuple[str, bytes]] = []

    if src.is_file() and src.suffix.lower() == ".zip":
        with zipfile.ZipFile(src, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm = info.filename.replace("\\", "/").lstrip("./")
                if ".crswap" in norm.lower():
                    stats["skipped_crswap"] += 1
                    continue
                if info.file_size == 0:
                    stats["skipped_zero_byte"] += 1
                    continue
                if norm == "src/data/presets.ts" or norm.endswith("/src/data/presets.ts"):
                    presets_ts_text = zf.read(info).decode("utf-8", errors="replace")
                elif norm == "预设全表.md" or norm.endswith("/预设全表.md"):
                    presets_md_text = zf.read(info).decode("utf-8", errors="replace")
                elif ("/合集/" in f"/{norm}") and (norm.endswith(".card.json") or norm.endswith(".workflow.json")):
                    collection_files.append((norm, zf.read(info)))
    elif src.is_dir():
        for p in sorted(src.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(src).as_posix()
            if ".crswap" in rel.lower():
                stats["skipped_crswap"] += 1
                continue
            if p.stat().st_size == 0:
                stats["skipped_zero_byte"] += 1
                continue
            if rel == "src/data/presets.ts":
                presets_ts_text = p.read_text(encoding="utf-8", errors="replace")
            elif rel == "预设全表.md":
                presets_md_text = p.read_text(encoding="utf-8", errors="replace")
            elif rel.startswith("合集/") and (rel.endswith(".card.json") or rel.endswith(".workflow.json")):
                collection_files.append((rel, p.read_bytes()))
    else:
        raise ValueError(f"仅支持 .zip 压缩包或本地目录: {src}")

    public_outfits: List[Dict[str, Any]] = []
    private_outfits: List[Dict[str, Any]] = []
    public_sigs: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    private_sigs: Dict[Tuple[str, ...], Dict[str, Any]] = {}

    public_ids: set[str] = set()
    private_ids: set[str] = set()

    def register_preset(item: Dict[str, Any], is_priv: bool, allow_sig_dedup: bool = True) -> None:
        sig = _normalize_outfit_signature(item["outfit_layer"])
        if not sig:
            return
        bucket_list = private_outfits if is_priv else public_outfits
        bucket_sigs = private_sigs if is_priv else public_sigs
        bucket_ids = private_ids if is_priv else public_ids

        oid = str(item["id"])
        if oid in bucket_ids:
            return
        if allow_sig_dedup and sig in bucket_sigs:
            existing = bucket_sigs[sig]
            existing["sample_count"] = int(existing.get("sample_count", 1)) + 1
            refs = list(existing.get("source_refs", []))
            if item.get("source") and item["source"] not in refs and len(refs) < 10:
                refs.append(item["source"])
            existing["source_refs"] = refs
            return
        entry = dict(item)
        entry["is_private"] = bool(is_priv)
        entry.setdefault("sample_count", 1)
        entry.setdefault("source_refs", [entry["source"]] if entry.get("source") else [])
        bucket_sigs.setdefault(sig, entry)
        bucket_ids.add(oid)
        bucket_list.append(entry)

    # 1. 解析 src/data/presets.ts（主预设表，完整保留官方 ID）
    if presets_ts_text:
        ts_items = parse_presets_ts_outfits(presets_ts_text)
        stats["parsed_presets_ts"] = len(ts_items)
        for it in ts_items:
            register_preset(it, is_priv=False, allow_sig_dedup=False)

    # 2. 解析 预设全表.md（互补校验，不重复）
    if presets_md_text:
        md_items = parse_presets_md_outfits(presets_md_text)
        stats["parsed_presets_md"] = len(md_items)
        for it in md_items:
            register_preset(it, is_priv=False, allow_sig_dedup=False)

    # 3. 扫描 合集/ 下有效的 .card.json（优先）与无卡兜底的 .workflow.json
    card_parents = {
        rel.rsplit("/", 1)[0]
        for rel, _raw in collection_files
        if rel.endswith(".card.json")
    }

    pub_card_idx = 0
    priv_card_idx = 0
    used_ids = {it["id"] for it in public_outfits}

    for rel, raw_bytes in sorted(collection_files, key=lambda x: x[0]):
        parent = rel.rsplit("/", 1)[0]
        is_priv_path = "/_私密区/" in f"/{rel}"
        pos_text = ""
        title = ""
        extra_tags: List[str] = []
        is_priv = is_priv_path

        try:
            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue

        if rel.endswith(".card.json") and isinstance(parsed, dict):
            is_priv = is_priv_path or bool(parsed.get("isPrivate", False))
            pos_text = str(parsed.get("fineTunedPositive") or parsed.get("extractedPositive") or "")
            title = str(parsed.get("title") or parent.split("/")[-1]).strip().rstrip("_")
            extra_tags = [str(t) for t in parsed.get("tags", []) if str(t).strip()]
            if is_priv:
                stats["scanned_private_cards"] += 1
            else:
                stats["scanned_public_cards"] += 1
        elif rel.endswith(".workflow.json") and parent not in card_parents and isinstance(parsed, dict):
            pos_text = extract_positive_from_workflow_json(parsed)
            title = parent.split("/")[-1]
            if is_priv:
                stats["scanned_private_workflows"] += 1
            else:
                stats["scanned_public_workflows"] += 1
        else:
            continue

        cloth_tags = extract_clothing_tags_from_prompt(pos_text)
        if not cloth_tags:
            continue
        outfit_layer = ", ".join(cloth_tags)
        sig = _normalize_outfit_signature(outfit_layer)
        if not sig:
            continue

        if is_priv:
            priv_card_idx += 1
            oid = _slugify_card_id("priv-outfit", title, priv_card_idx)
            while oid in {x["id"] for x in private_outfits}:
                priv_card_idx += 1
                oid = f"{oid}-{priv_card_idx}"
            zh_name = summarize_clothing_zh(cloth_tags, fallback_title=title)
            style = "私密区合集 · 隔离管理"
            item = {
                "id": oid,
                "name": zh_name,
                "style": style,
                "default_weight": 1.5,
                "outfit_layer": outfit_layer,
                "keywords": build_keywords_for_outfit(oid, zh_name, style, outfit_layer, extra_tags=extra_tags),
                "source": rel,
                "is_private": True,
            }
            register_preset(item, is_priv=True)
        else:
            pub_card_idx += 1
            oid = _slugify_card_id("card-outfit", title, pub_card_idx)
            if oid in used_ids:
                oid = f"{oid}-{pub_card_idx}"
            used_ids.add(oid)
            zh_name = summarize_clothing_zh(cloth_tags, fallback_title=title)
            subdir = rel.split("/")[1] if "/" in rel else "合集"
            style = f"合集/{subdir} · 卡片提取"
            item = {
                "id": oid,
                "name": zh_name,
                "style": style,
                "default_weight": 1.5,
                "outfit_layer": outfit_layer,
                "keywords": build_keywords_for_outfit(oid, zh_name, style, outfit_layer, extra_tags=extra_tags),
                "source": rel,
                "is_private": False,
            }
            register_preset(item, is_priv=False)

    return {
        "stats": stats,
        "public_outfits": public_outfits,
        "private_outfits": private_outfits,
    }


# ==============================================================================
# 独立服装预设库管理器（outfit_presets.json + private_outfit_presets.json 隔离双库）
# ==============================================================================

class OutfitPresetStore:
    """
    管理独立沉淀的服装预设库：
    - public_path (`outfit_presets.json`): 公共服装预设（含内置 56 条 + 合集公开区提取）
    - private_path (`private_outfit_presets.json`): 合集/_私密区 隔离服装预设（默认不与公共预设混合）
    """

    def __init__(
        self,
        public_path: Path = DEFAULT_OUTFIT_PRESETS_PATH,
        private_path: Path = DEFAULT_PRIVATE_OUTFIT_PRESETS_PATH,
        auto_seed: bool = True,
    ):
        self.public_path = Path(public_path)
        self.private_path = Path(private_path)
        self.public_outfits: Dict[str, Dict[str, Any]] = {}
        self.private_outfits: Dict[str, Dict[str, Any]] = {}
        if auto_seed and not self.public_path.exists():
            self._seed_builtin_public()
            self.save_public()
        else:
            self.load()

    def _seed_builtin_public(self) -> None:
        self.public_outfits = {}
        for raw in BUILTIN_BACKUP_OUTFITS:
            oid = raw["id"]
            self.public_outfits[oid] = {
                "id": oid,
                "name": raw["name"],
                "style": raw["style"],
                "default_weight": raw.get("default_weight", 1.5),
                "outfit_layer": raw["outfit_layer"],
                "keywords": build_keywords_for_outfit(oid, raw["name"], raw["style"], raw["outfit_layer"]),
                "source": "src/data/presets.ts (builtin-seed)",
                "is_private": False,
            }

    def load(self) -> None:
        if self.public_path.exists():
            data = json.loads(self.public_path.read_text(encoding="utf-8"))
            items = data.get("outfits", data) if isinstance(data, dict) else data
            self.public_outfits = {}
            if isinstance(items, dict):
                for oid, item in items.items():
                    if isinstance(item, dict):
                        self.public_outfits[str(oid)] = self._normalize_loaded_item(str(oid), item, is_priv=False)
            elif isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("id"):
                        oid = str(item["id"])
                        self.public_outfits[oid] = self._normalize_loaded_item(oid, item, is_priv=False)
        else:
            self._seed_builtin_public()

        self.private_outfits = {}
        if self.private_path.exists():
            pdata = json.loads(self.private_path.read_text(encoding="utf-8"))
            pitems = pdata.get("outfits", pdata) if isinstance(pdata, dict) else pdata
            if isinstance(pitems, dict):
                for oid, item in pitems.items():
                    if isinstance(item, dict):
                        self.private_outfits[str(oid)] = self._normalize_loaded_item(str(oid), item, is_priv=True)
            elif isinstance(pitems, list):
                for item in pitems:
                    if isinstance(item, dict) and item.get("id"):
                        oid = str(item["id"])
                        self.private_outfits[oid] = self._normalize_loaded_item(oid, item, is_priv=True)

    @staticmethod
    def _normalize_loaded_item(oid: str, raw: Dict[str, Any], is_priv: bool) -> Dict[str, Any]:
        layer = ", ".join(sanitize_clothing_tags(_split_tags(str(raw.get("outfit_layer", "")))))
        name = str(raw.get("name", oid)).strip()
        style = str(raw.get("style", "私密区隔离" if is_priv else "服装预设")).strip()
        kws = raw.get("keywords") or build_keywords_for_outfit(oid, name, style, layer)
        return {
            "id": oid,
            "name": name,
            "style": style,
            "default_weight": float(raw.get("default_weight", 1.5)),
            "outfit_layer": layer,
            "keywords": list(kws),
            "source": str(raw.get("source", "")),
            "sample_count": int(raw.get("sample_count", 1)),
            "source_refs": list(raw.get("source_refs", [])),
            "is_private": bool(is_priv),
        }

    def save_public(self) -> None:
        self.public_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "dp-coach-outfit-presets-v1",
            "isolation_policy": "严格隔离四角色共用内置体型段与 _私密区；不含任何体型或年龄词",
            "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "count": len(self.public_outfits),
            "outfits": self.public_outfits,
        }
        self.public_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def save_private(self) -> None:
        self.private_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "dp-coach-private-outfit-presets-v1",
            "isolation_policy": "仅存放合集/_私密区（isPrivate=true）隔离提取服装；默认不与常规预设混合，且不含任何体型或年龄词",
            "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "count": len(self.private_outfits),
            "outfits": self.private_outfits,
        }
        self.private_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def import_from_source(self, source_path: Path) -> Dict[str, Any]:
        extracted = extract_outfits_from_source(source_path)
        pub_added = 0
        pub_updated = 0
        priv_added = 0
        priv_updated = 0

        existing_pub_sigs = {
            _normalize_outfit_signature(v["outfit_layer"]): k
            for k, v in self.public_outfits.items()
            if _normalize_outfit_signature(v["outfit_layer"])
        }
        for item in extracted["public_outfits"]:
            oid = item["id"]
            sig = _normalize_outfit_signature(item["outfit_layer"])
            if oid in self.public_outfits:
                self.public_outfits[oid] = item
                pub_updated += 1
            elif sig in existing_pub_sigs:
                target_oid = existing_pub_sigs[sig]
                cur = self.public_outfits[target_oid]
                cur["keywords"] = list(dict.fromkeys([*cur.get("keywords", []), *item.get("keywords", [])]))
                cur["sample_count"] = int(cur.get("sample_count", 1)) + int(item.get("sample_count", 1))
                pub_updated += 1
            else:
                self.public_outfits[oid] = item
                if sig:
                    existing_pub_sigs[sig] = oid
                pub_added += 1

        existing_priv_sigs = {
            _normalize_outfit_signature(v["outfit_layer"]): k
            for k, v in self.private_outfits.items()
            if _normalize_outfit_signature(v["outfit_layer"])
        }
        for item in extracted["private_outfits"]:
            oid = item["id"]
            sig = _normalize_outfit_signature(item["outfit_layer"])
            if oid in self.private_outfits:
                self.private_outfits[oid] = item
                priv_updated += 1
            elif sig in existing_priv_sigs:
                target_oid = existing_priv_sigs[sig]
                cur = self.private_outfits[target_oid]
                cur["keywords"] = list(dict.fromkeys([*cur.get("keywords", []), *item.get("keywords", [])]))
                cur["sample_count"] = int(cur.get("sample_count", 1)) + int(item.get("sample_count", 1))
                priv_updated += 1
            else:
                self.private_outfits[oid] = item
                if sig:
                    existing_priv_sigs[sig] = oid
                priv_added += 1

        self.save_public()
        if self.private_outfits:
            self.save_private()

        return {
            "stats": extracted["stats"],
            "public_added": pub_added,
            "public_updated": pub_updated,
            "public_total": len(self.public_outfits),
            "private_added": priv_added,
            "private_updated": priv_updated,
            "private_total": len(self.private_outfits),
            "public_path": str(self.public_path),
            "private_path": str(self.private_path),
        }

    def to_outfit_dict(self, include_private: bool = False) -> Dict[str, Dict[str, Any]]:
        merged = {k: dict(v) for k, v in self.public_outfits.items()}
        if include_private:
            for k, v in self.private_outfits.items():
                merged[k] = dict(v)
        return merged

    def search(self, query: str = "", include_private: bool = False) -> List[Dict[str, Any]]:
        pool = list(self.public_outfits.values())
        if include_private:
            pool.extend(self.private_outfits.values())
        q = (query or "").strip().lower()
        if not q:
            return [dict(x) for x in pool]

        tokens = [tok for tok in re.split(r"[\s,，+/]+", q) if tok]
        scored: List[Tuple[int, Dict[str, Any]]] = []
        for item in pool:
            oid = str(item.get("id", "")).lower()
            name = str(item.get("name", "")).lower()
            style = str(item.get("style", "")).lower()
            layer = str(item.get("outfit_layer", "")).lower()
            kws = " ".join(str(k).lower() for k in item.get("keywords", []))
            blob = f"{oid} {name} {style} {kws} {layer}"
            if not all(tok in blob for tok in tokens):
                continue
            score = 0
            if q == oid or q == name:
                score += 100
            for tok in tokens:
                if tok in name:
                    score += 10
                if tok in oid:
                    score += 8
                if tok in style:
                    score += 5
                if tok in kws:
                    score += 4
                if tok in layer:
                    score += 2
            scored.append((score, dict(item)))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [x[1] for x in scored]
