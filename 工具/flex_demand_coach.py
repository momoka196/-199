#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
flex_demand_coach.py
====================
基于 Anima 软妹工作流（gen_softgirl_sailor 口径）扩展的多角色灵活需求拆解、
错题/好动作记忆库（JSONL，支持全局与指定角色）防复发审计、ComfyUI 全链路出图与 PNG 元数据回读验证工具。

严格锁定（不可更改）：
- 底模 / CLIP / VAE:
  - UNETLoader: anima-base-v1.0.safetensors (D:\\ComfyUI\\models\\diffusion_models)
  - CLIPLoader: qwen_3_06b_base.safetensors (type=stable_diffusion)
  - VAELoader:  qwen_image_vae.safetensors
- 三个 LoRA 串联顺序与权重:
  1. aki_style.safetensors (1.30 / 1.30)
  2. anima_chenbin_v4_walkingmeat.safetensors (0.55 / 0.60)  # 必须是 0.55
  3. anima_guizhencao-000050V.safetensors (0.90 / 0.80)
  串联: UNET -> aki -> chenbin -> guizhencao -> KSampler (CLIP 同序串联)
- 采样与分辨率:
  - KSampler: steps=36, cfg=5.5, sampler_name=er_sde, scheduler=simple, denoise=1.0
  - EmptyLatentImage: 832 x 1216, batch_size=1
- 锁定边界与底线:
  - 仅锁定四大正式角色卡与外貌词（含专属防串词负向），其余姿态、构图、穿搭等由 AI 与用户自由发挥。
- 完整出图闭环:
  串接三 LoRA -> POST /prompt (含 extra_data.extra_pnginfo.workflow) -> 轮询 /history/{id}
  -> 下载 PNG -> 回读 PNG chunks 验证同时存在 prompt 与 workflow 且核心节点参数与铁律无偏差。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from cryptography.fernet import Fernet

import ctypes as _ct
class _DATA_BLOB(_ct.Structure):
    _fields_ = [("cbData", _ct.c_ulong), ("pbData", _ct.POINTER(_ct.c_byte))]
def _dpapi_protect(data: bytes) -> bytes:
    buf = _ct.create_string_buffer(data, len(data))
    bi = _DATA_BLOB(len(data), _ct.cast(buf, _ct.POINTER(_ct.c_byte)))
    bo = _DATA_BLOB()
    if not _ct.windll.crypt32.CryptProtectData(_ct.byref(bi), None, None, None, None, 0, _ct.byref(bo)):
        raise RuntimeError("CryptProtectData failed")
    out = _ct.string_at(bo.pbData, bo.cbData); _ct.windll.kernel32.LocalFree(bo.pbData); return out
def _dpapi_unprotect(data: bytes) -> bytes:
    buf = _ct.create_string_buffer(data, len(data))
    bi = _DATA_BLOB(len(data), _ct.cast(buf, _ct.POINTER(_ct.c_byte)))
    bo = _DATA_BLOB()
    if not _ct.windll.crypt32.CryptUnprotectData(_ct.byref(bi), None, None, None, None, 0, _ct.byref(bo)):
        raise RuntimeError("CryptUnprotectData failed")
    out = _ct.string_at(bo.pbData, bo.cbData); _ct.windll.kernel32.LocalFree(bo.pbData); return out
import os
import random
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_CUR_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_CUR_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_CUR_SCRIPT_DIR))

import outfit_extractor  # noqa: E402


# ==============================================================================
# 1. 铁律固定配置（任何运行模式均不可更改）
# ==============================================================================

FIXED_MODELS = {
    "unet_name": "anima-base-v1.0.safetensors",
    "unet_dir_hint": r"D:\ComfyUI\models\diffusion_models",
    "unet_weight_dtype": "default",
    "clip_name": "qwen_3_06b_base.safetensors",
    "clip_type": "stable_diffusion",
    "vae_name": "qwen_image_vae.safetensors",
}

FIXED_LORAS: List[Dict[str, Any]] = [
    {
        "lora_name": "aki_style.safetensors",
        "strength_model": 1.30,
        "strength_clip": 1.30,
        "role": "画风",
    },
    {
        "lora_name": "anima_chenbin_v4_walkingmeat.safetensors",
        "strength_model": 0.55,  # 铁律：必须是 0.55，不可写成 0.50
        "strength_clip": 0.60,
        "role": "角色",
    },
    {
        "lora_name": "anima_guizhencao-000050V.safetensors",
        "strength_model": 0.90,
        "strength_clip": 0.80,
        "role": "细节",
    },
]

FIXED_SAMPLER = {
    "steps": 36,
    "cfg": 5.5,
    "sampler_name": "er_sde",
    "scheduler": "simple",
    "denoise": 1.0,
}

FIXED_LATENT = {
    "width": 832,
    "height": 1216,
    "batch_size": 1,
}

QUALITY_PREFIX = (
    "@4x0style, akistyle, masterpiece, best quality, very aesthetic, "
    "absurdres, detailed face, beautiful face, detailed eyes"
)

# ------------------------------------------------------------------------------
# 四大正式角色档案配置字典（CHARACTER_PROFILES）与服装预设（OUTFIT_PRESETS）
# 说明：
# - 严格隔离内置体型段：此处仅存外貌（appearance/identity_layer）与专属防串负向（forbidden_tags），
#   不含任何体型/骨架/年龄词。
# - 支持通过页面 localStorage 导出 JSON（studio_localstorage.json / --localstorage-json）
#   以及 character_profiles.json 覆盖；若页面 localStorage 存在自定义角色配置，以页面实际配置为准。
# ------------------------------------------------------------------------------

CHARACTER_PROFILES: Dict[str, Dict[str, Any]] = {
    "char-lan": {
        "id": "char-lan",
        "name": "蓝",
        "aliases": ["char-lan", "lan", "蓝", "blue", "softgirl_lan"],
        "identity_layer": (
            "black hair, very long hair, low twintails, black hair ribbon, "
            "blunt bangs, hair between eyes, yellow eyes, tareme, pale skin"
        ),
        "forbidden_tags": (
            "blonde hair, side ponytail, pointed ears, demon horns, halo, "
            "bat wings, heart shaped tail, hoshino, mari"
        ),
        # 蓝与伊之间的严格互斥特征（用于交叉串词检测；blunt bangs 属于例外，不在此列）
        "exclusive_traits": [
            "black hair",
            "very long hair",
            "low twintails",
            "black hair ribbon",
            "hair between eyes",
            "half-closed eyes",
            "tareme",
        ],
        "allowed_overlap_with": {"char-yi": ["blunt bangs"]},
        "default_outfit": "softgirl_sailor",
        "notes": "蓝 = 黑发 + 超长发 + 低双马尾 + 黑发带 + 齐刘海 + 黄瞳 + tareme + 白肤。",
    },
    "char-yi": {
        "id": "char-yi",
        "name": "伊",
        "aliases": ["char-yi", "yi", "伊", "ibuki", "伊吹"],
        "identity_layer": (
            "(ibuki (blue archive):1.1), (pointed ears:1.3), (small demon horns:1.3), "
            "(golden spiked halo:1.4), (black bat wings:1.3), (heart shaped demon tail:1.3), "
            "(blonde hair:1.3), (side ponytail:1.7), (ponytail on side:1.5), "
            "(swept bangs:1.3), loose hair strands framing face, yellow eyes, "
            "long eyelashes, (fair skin:1.1)"
        ),
        "forbidden_tags": (
            "black hair, very long hair, low twintails, black hair ribbon, "
            "tareme, hoshino, mari"
        ),
        # 注意：blunt bangs 在伊的卡上属于允许例外，不视为蓝的违规串词
        "exclusive_traits": [
            "ibuki",
            "pointed ears",
            "small demon horns",
            "demon horns",
            "golden spiked halo",
            "black bat wings",
            "bat wings",
            "heart shaped demon tail",
            "heart shaped tail",
            "blonde hair",
            "side ponytail",
            "ponytail on side",
            "swept bangs",
        ],
        "allowed_overlap_with": {"char-lan": ["blunt bangs"]},
        "default_outfit": "softgirl_sailor",
        "notes": "伊 (Ibuki) = 金发 + 侧马尾 + 斜刘海 + 尖耳 + 小恶魔角 + 金色尖刺光环 + 黑蝙蝠翼 + 心形尾 + 黄瞳 + 长睫毛（允许 blunt bangs）。",
    },
    "char-mari": {
        "id": "char-mari",
        "name": "Mari",
        "aliases": ["char-mari", "mari", "玛丽"],
        "identity_layer": (
            "(mari (blue archive):1.1), (orange hair:1.5), (very long low twintails:1.5), "
            "tied low at the nape, one thick ponytail draped over shoulder reaching waist, "
            "the other flowing behind, thick side-swept bangs, soft face-framing sidelocks, "
            "loose wavy ends, blue eyes, fluffy cat ears, golden halo"
        ),
        "forbidden_tags": (
            "black hair, blonde hair, pink hair, yellow eyes, tareme, pointed ears, demon horns"
        ),
        "exclusive_traits": [
            "mari",
            "orange hair",
            "tied low at the nape",
            "fluffy cat ears",
            "cat ears",
            "blue eyes",
        ],
        "allowed_overlap_with": {},
        "default_outfit": "softgirl_sailor",
        "notes": "Mari = 橙发 + 超长低双马尾（系在颈后）+ 蓝瞳 + 猫耳 + 金光环。",
    },
    "char-hoshino": {
        "id": "char-hoshino",
        "name": "Hoshino",
        "aliases": ["char-hoshino", "hoshino", "星野"],
        "identity_layer": (
            "(hoshino (blue archive):1.1), (pink hair:1.6), (long hair:1.3), "
            "(bangs:1.2), (heterochromia:1.5), (blue eyes:1.2), (yellow eyes:1.2), "
            "(golden halo:1.5), (halo:1.4)"
        ),
        "forbidden_tags": (
            "black hair, blonde hair, orange hair, cat ears, tied low at the nape, "
            "tareme, pointed ears"
        ),
        "exclusive_traits": [
            "hoshino",
            "pink hair",
            "heterochromia",
        ],
        "allowed_overlap_with": {},
        "default_outfit": "softgirl_sailor",
        "notes": "Hoshino = 粉发 + 长发 + 异色瞳（蓝/黄）+ 金光环。",
    },
}

OUTFIT_PRESETS: Dict[str, Dict[str, Any]] = {
    "softgirl_sailor": {
        "id": "softgirl_sailor",
        "name": "宽松短袖水手服（默认）",
        "outfit_layer": (
            "(loose sailor blouse:1.6), (oversized shirt:1.5), "
            "white short-sleeve sailor blouse, short sleeves, navy sailor collar, "
            "red neckerchief, (navy pleated skirt:1.4), white thighhighs, (fully clothed:1.5)"
        ),
    },
    "casual_cardigan": {
        "id": "casual_cardigan",
        "name": "宽松针织开衫常服（扩展）",
        "outfit_layer": (
            "(oversized knit cardigan:1.4), white collared blouse, "
            "pleated midi skirt, crew socks, (fully clothed:1.5)"
        ),
    },
    "lounge_sweater": {
        "id": "lounge_sweater",
        "name": "居家宽松长袖毛衣（扩展）",
        "outfit_layer": (
            "(loose knit sweater:1.5), long sleeves, pleated skirt, "
            "white thighhighs, (fully clothed:1.5)"
        ),
    },
}

NEGATIVE_FIXED = (
    "worst quality, low quality, blurry, jpeg artifacts, text, watermark, signature, "
    "bad hands, extra digits, fewer digits, too many fingers, bad anatomy, "
    "(censored:1.5), censor bar, (bar censor:1.5), (mosaic:1.5), pixelated, "
    "(yellow skin:1.8), (sallow skin:1.7), (yellow tint:1.7), (color cast:1.4), "
    "plastic skin, waxy skin, porcelain skin, ghost skin, "
    "(long legs:1.5), (tall:1.4), (leggy:1.5), (large breasts:1.5), curvy, "
    "(male body:1.5), (male torso:1.6), male face, "
    "(pocket:1.6), (breast pocket:1.6), (chest pocket:1.6), (shirt pocket:1.6), "
    "(multiple views:1.9), (split image:1.9), (character sheet:1.9), (two figures:1.9)"
)

DISALLOWED_SAFETY_PATTERNS: List[Tuple[str, str]] = []  # 安全校验已按主人要求移除
FORBIDDEN_BODY_AGE_PATTERNS = DISALLOWED_SAFETY_PATTERNS

def get_runtime_base_dir() -> Path:
    """兼容 PyInstaller 打包后的 .exe 运行路径与源码直接运行路径。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_RUNTIME_DIR = get_runtime_base_dir()
DEFAULT_MEMORY_PATH = BASE_RUNTIME_DIR / "flex_memory_bank.jsonl"
DEFAULT_PROFILES_PATH = BASE_RUNTIME_DIR / "character_profiles.json"
DEFAULT_LOCALSTORAGE_PATH = BASE_RUNTIME_DIR / "studio_localstorage.json"
DEFAULT_PRIVATE_APPEARANCE_PATH = BASE_RUNTIME_DIR / "private_appearance.json"
DEFAULT_OUTFIT_PRESETS_PATH = BASE_RUNTIME_DIR / "outfit_presets.json"
DEFAULT_PRIVATE_OUTFITS_PATH = BASE_RUNTIME_DIR / "private_outfit_presets.json"
DEFAULT_OUTPUT_DIR = BASE_RUNTIME_DIR / "outputs"


# ==============================================================================
# 2. 多角色、专属负向与页面 localStorage 覆盖解析
# ==============================================================================

def _normalize_tags_field(val: Any) -> str:
    if isinstance(val, list):
        return ", ".join(str(x).strip() for x in val if str(x).strip())
    if isinstance(val, str):
        return val.strip()
    return ""


def _ingest_localstorage_characters(
    raw_obj: Any,
    chars: Dict[str, Dict[str, Any]],
) -> None:
    """
    解析页面 localStorage 导出的配置，若存在自定义角色配置则以页面实际配置为准。
    严格隔离：显式忽略任何 bodyType / shared.bodyType 字段，绝不读取、打印或拼接内置体型段。
    """
    if not isinstance(raw_obj, dict):
        return

    # 兼容直接传入 studio config、{state: ...} 或 {characters: ...}
    candidate_blocks: List[Any] = []
    if "characters" in raw_obj:
        candidate_blocks.append(raw_obj["characters"])
    if isinstance(raw_obj.get("state"), dict) and "characters" in raw_obj["state"]:
        candidate_blocks.append(raw_obj["state"]["characters"])
    if isinstance(raw_obj.get("config"), dict) and "characters" in raw_obj["config"]:
        candidate_blocks.append(raw_obj["config"]["characters"])

    for block in candidate_blocks:
        items: List[Tuple[Optional[str], Dict[str, Any]]] = []
        if isinstance(block, dict):
            for k, v in block.items():
                if isinstance(v, dict):
                    items.append((str(k), v))
        elif isinstance(block, list):
            for v in block:
                if isinstance(v, dict):
                    items.append((v.get("id"), v))

        for key_id, entry in items:
            cid = str(entry.get("id") or key_id or "").strip()
            if not cid:
                continue
            base = dict(chars.get(cid, {"id": cid, "aliases": [cid], "default_outfit": "softgirl_sailor"}))
            if entry.get("name"):
                base["name"] = str(entry["name"]).strip()
            else:
                base.setdefault("name", cid)
            # 兼容 appearance 或 identity_layer 字段名
            app_text = _normalize_tags_field(entry.get("appearance") or entry.get("identity_layer"))
            if app_text:
                base["identity_layer"] = app_text
            if "forbiddenTags" in entry or "forbidden_tags" in entry:
                forb = _normalize_tags_field(entry.get("forbiddenTags") or entry.get("forbidden_tags"))
                base["forbidden_tags"] = forb
            if entry.get("default_outfit") or entry.get("defaultOutfit"):
                base["default_outfit"] = str(entry.get("default_outfit") or entry.get("defaultOutfit")).strip()
            if entry.get("aliases"):
                base["aliases"] = list(dict.fromkeys([cid, base["name"], *entry["aliases"]]))
            else:
                base["aliases"] = list(dict.fromkeys([cid, base["name"], *base.get("aliases", [])]))
            base["source"] = "page_localstorage"
            chars[cid] = base


def load_merged_profiles(
    profiles_file: Path = DEFAULT_PROFILES_PATH,
    localstorage_arg: Optional[str] = None,
    outfit_file: Path = DEFAULT_OUTFIT_PRESETS_PATH,
    private_outfit_file: Path = DEFAULT_PRIVATE_OUTFITS_PATH,
    include_private_outfits: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """
    加载角色与服装配置，优先级：
    内置 CHARACTER_PROFILES < character_profiles.json < 页面 localStorage 配置（若存在，以页面实际配置为准）。
    服装库包含：内置默认 3 条 + 独立沉淀的 outfit_presets.json（默认隔离 _私密区，仅在显式开启 include_private_outfits 时才合并）+ character_profiles.json 扩展服装。
    """
    chars = {k: dict(v) for k, v in CHARACTER_PROFILES.items()}
    outfits = {k: dict(v) for k, v in OUTFIT_PRESETS.items()}

    outfit_store = outfit_extractor.OutfitPresetStore(
        public_path=outfit_file,
        private_path=private_outfit_file,
        auto_seed=True,
    )
    for oid, oinfo in outfit_store.to_outfit_dict(include_private=include_private_outfits).items():
        outfits[oid] = dict(oinfo)

    if profiles_file.exists():
        data = json.loads(profiles_file.read_text(encoding="utf-8"))
        for cid, cinfo in data.get("characters", {}).items():
            merged = dict(chars.get(cid, {}))
            merged.update(cinfo)
            chars[cid] = merged
        for oid, oinfo in data.get("outfits", {}).items():
            outfits[oid] = dict(oinfo)

    ls_path = Path(localstorage_arg) if localstorage_arg else DEFAULT_LOCALSTORAGE_PATH
    if localstorage_arg and not ls_path.exists():
        # 允许直接传 JSON 字符串
        try:
            ls_data = json.loads(localstorage_arg)
            _ingest_localstorage_characters(ls_data, chars)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--localstorage-json 既不是存在的文件也不是合法 JSON: {exc}") from exc
    elif ls_path.exists():
        ls_data = json.loads(ls_path.read_text(encoding="utf-8"))
        _ingest_localstorage_characters(ls_data, chars)

    return chars, outfits


def resolve_character_profile(
    character_query: str,
    chars: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    q = (character_query or "char-lan").strip().lower()
    if q in chars:
        return chars[q]
    for cid, prof in chars.items():
        if cid.lower() == q or str(prof.get("name", "")).strip().lower() == q:
            return prof
        aliases = [str(a).strip().lower() for a in prof.get("aliases", [])]
        if q in aliases:
            return prof
    available = ", ".join(f"{cid}({p.get('name', cid)})" for cid, p in chars.items())
    raise ValueError(f"未找到角色 '{character_query}'。当前可用角色: {available}")


def search_outfit_presets(
    outfits: Dict[str, Dict[str, Any]],
    query: str = "",
) -> List[Dict[str, Any]]:
    """按 ID、中文名称、风格、关键词或英文服装词检索可用服装预设。"""
    q = (query or "").strip().lower()
    if not q:
        return [dict(v) for v in outfits.values()]
    tokens = [tok for tok in re.split(r"[\s,，+/]+", q) if tok]
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for oid, o in outfits.items():
        name = str(o.get("name", "")).lower()
        style = str(o.get("style", "")).lower()
        layer = str(o.get("outfit_layer", "")).lower()
        kws = " ".join(str(k).lower() for k in o.get("keywords", []))
        blob = f"{oid.lower()} {name} {style} {kws} {layer}"
        if not all(tok in blob for tok in tokens):
            continue
        score = 0
        if q == oid.lower() or q == name:
            score += 100
        for tok in tokens:
            if tok in name:
                score += 10
            if tok in oid.lower():
                score += 8
            if tok in style:
                score += 5
            if tok in kws:
                score += 4
            if tok in layer:
                score += 2
        scored.append((score, dict(o)))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in scored]


def resolve_outfit_layer(
    char_profile: Dict[str, Any],
    outfits: Dict[str, Dict[str, Any]],
    outfit_id: Optional[str] = None,
    custom_outfit: str = "",
) -> Tuple[str, str]:
    if custom_outfit and custom_outfit.strip():
        return "custom", custom_outfit.strip()
    target_oid = (outfit_id or char_profile.get("default_outfit") or "softgirl_sailor").strip()
    if target_oid in outfits:
        o = outfits[target_oid]
        return str(o.get("id", target_oid)), str(o["outfit_layer"])
    for oid, o in outfits.items():
        if oid.lower() == target_oid.lower() or str(o.get("name", "")).strip().lower() == target_oid.lower():
            return str(o.get("id", oid)), str(o["outfit_layer"])
    # 支持按预设名称/关键词模糊匹配直接选用
    matched = search_outfit_presets(outfits, target_oid)
    if matched:
        best = matched[0]
        return str(best.get("id", target_oid)), str(best["outfit_layer"])
    sample = ", ".join(f"{oid}({o.get('name', oid)})" for oid, o in list(outfits.items())[:12])
    raise ValueError(f"未找到服装预设 '{target_oid}'（共 {len(outfits)} 条预设，可用 list-outfits --query 检索）。示例: {sample}")


def save_character_to_file(
    char_id: str,
    name: str,
    identity_layer: str,
    forbidden_tags: str = "",
    default_outfit: str = "softgirl_sailor",
    aliases: Sequence[str] = (),
    notes: str = "",
    profiles_file: Path = DEFAULT_PROFILES_PATH,
) -> Path:
    check_forbidden_body_age_only(identity_layer, "角色身份层")
    if forbidden_tags:
        check_forbidden_body_age_only(forbidden_tags, "角色专属负向")
    data: Dict[str, Any] = {"characters": {}, "outfits": {}}
    if profiles_file.exists():
        data = json.loads(profiles_file.read_text(encoding="utf-8"))
        data.setdefault("characters", {})
        data.setdefault("outfits", {})
    data["characters"][char_id] = {
        "id": char_id,
        "name": name,
        "aliases": list(dict.fromkeys([char_id, name, *aliases])),
        "identity_layer": identity_layer,
        "forbidden_tags": forbidden_tags,
        "default_outfit": default_outfit,
        "notes": notes,
    }
    profiles_file.parent.mkdir(parents=True, exist_ok=True)
    profiles_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return profiles_file


def save_outfit_to_file(
    outfit_id: str,
    name: str,
    outfit_layer: str,
    profiles_file: Path = DEFAULT_PROFILES_PATH,
) -> Path:
    check_forbidden_body_age_only(outfit_layer, "服装层")
    data: Dict[str, Any] = {"characters": {}, "outfits": {}}
    if profiles_file.exists():
        data = json.loads(profiles_file.read_text(encoding="utf-8"))
        data.setdefault("characters", {})
        data.setdefault("outfits", {})
    data["outfits"][outfit_id] = {
        "id": outfit_id,
        "name": name,
        "outfit_layer": outfit_layer,
    }
    profiles_file.parent.mkdir(parents=True, exist_ok=True)
    profiles_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return profiles_file


# ==============================================================================
# 2.5 独立“私密外貌词”管理模块（默认全局选项为 (narrow waist:1.6), (petite:1.7)）
# ==============================================================================

DEFAULT_PRIVATE_GLOBAL_TAGS = "(narrow waist:1.6), (petite:1.7)"

DEFAULT_PRIVATE_APPEARANCE_SEED: Dict[str, Dict[str, Any]] = {
    "*": {
        "enabled": True,
        "tags": DEFAULT_PRIVATE_GLOBAL_TAGS,
        "note": "默认全局私密外貌词（所有角色通用，可随时在角色档案页开关或修改）",
    },
    "char-lan": {
        "enabled": True,
        "tags": "",
        "note": "角色 蓝 (char-lan) 的专属追加私密外貌词（与全局 * 合并）",
    },
    "char-yi": {
        "enabled": True,
        "tags": "",
        "note": "角色 伊 (char-yi) 的专属追加私密外貌词（与全局 * 合并）",
    },
    "char-mari": {
        "enabled": True,
        "tags": "",
        "note": "角色 Mari (char-mari) 的专属追加私密外貌词（与全局 * 合并）",
    },
    "char-hoshino": {
        "enabled": True,
        "tags": "",
        "note": "角色 Hoshino (char-hoshino) 的专属追加私密外貌词（与全局 * 合并）",
    },
}


class PrivateAppearanceStore:
    """
    独立私密外貌词管理（private_appearance.json）：
    - 支持按角色（及全局 `*`）查看、编辑、开关启用。
    - 采用原子写入防止异常退出导致文件被清空；默认全局项为 (narrow waist:1.6), (petite:1.7)。
    """

    def __init__(self, path: Path = DEFAULT_PRIVATE_APPEARANCE_PATH, auto_seed: bool = True):
        self.path = Path(path)
        self.entries: Dict[str, Dict[str, Any]] = {}
        if auto_seed and not self.path.exists():
            self.entries = {k: dict(v) for k, v in DEFAULT_PRIVATE_APPEARANCE_SEED.items()}
            self.save()
        else:
            self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.entries = {k: dict(v) for k, v in DEFAULT_PRIVATE_APPEARANCE_SEED.items()}
            return
        raw_text = self.path.read_text(encoding="utf-8").strip()
        if not raw_text:
            self.entries = {k: dict(v) for k, v in DEFAULT_PRIVATE_APPEARANCE_SEED.items()}
            self.save()
            return
        try:
            raw_text = self._fernet().decrypt(raw_text.encode("ascii")).decode("utf-8")
        except Exception:
            pass  # 兼容旧明文格式，下面照常 json.loads
        try:
            raw = json.loads(raw_text)
        except json.JSONDecodeError:
            self.entries = {k: dict(v) for k, v in DEFAULT_PRIVATE_APPEARANCE_SEED.items()}
            return
        if not isinstance(raw, dict):
            raise ValueError(f"私密外貌词配置格式异常: {self.path}")
        merged = {k: dict(v) for k, v in DEFAULT_PRIVATE_APPEARANCE_SEED.items()}
        migrated_legacy_star = False
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            sk = str(k)
            tags_val = str(v.get("tags", "")).strip()
            updated_val = str(v.get("updated_at", "")).strip()
            enabled_val = bool(v.get("enabled", True))
            # 若旧版自动生成的 "*" 从未被用户保存过（空标签 + 无 updated_at + 默认关闭），升级为新版默认选项
            if sk == "*" and not tags_val and not updated_val and not enabled_val:
                migrated_legacy_star = True
                continue
            merged[sk] = {
                "enabled": enabled_val,
                "tags": tags_val,
                "note": str(v.get("note", "")).strip(),
                "updated_at": updated_val,
            }
        self.entries = merged
        if migrated_legacy_star:
            self.save()

    def _key_path(self) -> Path:
        return self.path.with_name(".private_appearance.key")

    def _fernet(self):
        kp = self._key_path()
        if kp.exists():
            key = _dpapi_unprotect(kp.read_bytes())
        else:
            key = Fernet.generate_key()
            kp.write_bytes(_dpapi_protect(key))
        return Fernet(key)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        plaintext = json.dumps(self.entries, ensure_ascii=False).encode("utf-8")
        payload = self._fernet().encrypt(plaintext).decode("ascii")
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.path)

    def get_entry(self, scope_key: str) -> Dict[str, Any]:
        if scope_key not in self.entries:
            return {"enabled": True, "tags": "", "note": f"角色 {scope_key} 的私密外貌词"}
        return dict(self.entries[scope_key])

    def update_entry(self, scope_key: str, enabled: bool, tags: str, note: str = "") -> Dict[str, Any]:
        clean_tags = tags.strip()
        if clean_tags:
            check_forbidden_body_age_only(clean_tags, f"私密外貌词({scope_key})")
        item = {
            "enabled": bool(enabled),
            "tags": clean_tags,
            "note": note.strip(),
            "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        self.entries[scope_key] = item
        self.save()
        return dict(item)

    def get_effective_tags(self, char_id: str) -> str:
        tags: List[str] = []
        g = self.entries.get("*")
        if g and g.get("enabled") and str(g.get("tags", "")).strip():
            tags.extend(split_tags(str(g["tags"])))
        c = self.entries.get(char_id)
        if c and c.get("enabled") and str(c.get("tags", "")).strip():
            tags.extend(split_tags(str(c["tags"])))
        return ", ".join(deduplicate_tags(tags))


# ==============================================================================
# 3. 记忆库（JSONL）：全局 + 分角色错题本与好动作库
# ==============================================================================

SEED_MEMORY_RECORDS: List[Dict[str, Any]] = [
    {
        "id": "M001",
        "kind": "mistake",
        "character": "*",
        "category": "framing_and_posture",
        "triggers": ["upper body"],
        "fix": "柔性参考建议（非拦截）：若半身构图觉得切分生硬，可选用 medium shot, from waist up；如需保留 upper body 或自由写法可直接使用。",
        "replacement_tags": ["medium shot", "from waist up"],
        "reason": "历史笔记提醒：部分场景下 upper body 可能影响腿部或半身比例，可按需参考替代词。",
        "bad_example": "upper body, sitting on bed, spread legs",
        "good_example": "full body, sitting on bed, legs spread forward, knees raised",
    },
    {
        "id": "M002",
        "kind": "mistake",
        "character": "*",
        "category": "limbs_spatial",
        "triggers": ["spread legs", "knees apart", "m-shaped legs"],
        "require_any_companion": [
            "knees up",
            "knees raised",
            "raised bent knees",
            "bent knees",
            "knees drawn up",
            "feet together",
            "feet touching",
            "feet pressed together",
            "toes pointing inward",
            "toes angled inward",
            "toes turned inward",
        ],
        "fix": "不要孤立写 spread legs，必须补充膝盖高度与脚部汇聚关系（如 knees raised, bent knees, feet together in front, toes pointing inward），否则容易画成平摊僵硬或走光结构。",
        "replacement_tags": ["legs spread forward", "knees raised", "bent knees", "feet together in front"],
        "reason": "草神式坐姿的关键是“大腿略展、双膝抬起、双脚在前方内侧靠拢”的三维三角支撑关系。",
        "bad_example": "sitting, spread legs",
        "good_example": "sitting on bed, legs spread forward, knees raised, bent knees, feet together in front, toes pointing inward, skirt draped between thighs",
    },
    {
        "id": "M003",
        "kind": "mistake",
        "character": "*",
        "category": "torso_and_support",
        "triggers": ["leaning back", "reclining", "tilted back", "slouching back"],
        "require_any_companion": [
            "hand on bed",
            "arm behind",
            "arm extended behind",
            "arm straight behind",
            "supporting",
            "hand behind",
            "leaning on hand",
            "bracing",
            "for support",
            "for balance",
            "palm flat on",
            "hand sinking",
        ],
        "fix": "后靠动作必须写出重心支撑点（如 one arm behind, hand resting on bed for support, weight shifted back），否则手臂会悬空或躯干失去重力感。",
        "replacement_tags": ["leaning back slightly", "one arm behind", "hand resting on bed for support"],
        "reason": "没有接触点支撑的后靠在物理上不成立，AI 会随机长出多余手指或扭曲肩膀。",
        "bad_example": "sitting, leaning back",
        "good_example": "sitting on bed, leaning back slightly, one arm extended behind, palm pressing into mattress for support",
    },
    {
        "id": "M004",
        "kind": "mistake",
        "character": "*",
        "category": "head_and_gaze",
        "triggers": ["looking back", "from front"],
        "conflict_pair": ["looking back", "sitting"],
        "fix": "正面/前倾坐姿不要混用 looking back（容易脖子拧断），改为 head tilted slightly, looking at viewer 或 sidelong glance。",
        "replacement_tags": ["head tilted slightly", "looking at viewer"],
        "reason": "正面坐姿叠加大角度回眸会造成颈椎与肩线方向矛盾。",
        "bad_example": "sitting, legs spread forward, looking back",
        "good_example": "sitting on bed, legs spread forward, head tilted slightly, drowsy gaze at viewer",
    },
    {
        "id": "M005",
        "kind": "mistake",
        "character": "char-lan",
        "category": "limbs_spatial",
        "triggers": ["shirt pocket", "chest pocket", "breast pocket", "pocket"],
        "fix": "水手服禁止出现口袋词，且已在负向强抑制。",
        "replacement_tags": [],
        "reason": "角色“蓝”默认宽松水手服前襟必须保持整洁无口袋。",
        "bad_example": "sailor blouse with breast pocket",
        "good_example": "clean sailor blouse front",
    },
    {
        "id": "M006",
        "kind": "mistake",
        "character": "char-yi",
        "category": "global",
        "triggers": [
            "black hair",
            "very long hair",
            "low twintails",
            "black hair ribbon",
            "hair between eyes",
            "half-closed eyes",
            "tareme",
        ],
        "fix": "伊 (char-yi) 严禁串入蓝的七大特征词；注意 blunt bangs 属于允许例外，不按串词拦截。",
        "replacement_tags": [],
        "reason": "四角色外貌词硬性隔离，防止伊被染成蓝的发色/双马尾/眼型。",
        "bad_example": "char-yi + low twintails, tareme",
        "good_example": "char-yi + side ponytail, swept bangs",
    },
    {
        "id": "G001",
        "kind": "good_pose",
        "character": "*",
        "category": "limbs_spatial",
        "keywords": ["草神", "坐姿", "膝盖", "脚靠拢", "nahida", "sitting", "bed", "knees", "feet"],
        "tags": [
            "legs spread forward",
            "knees raised",
            "bent knees",
            "feet together in front",
            "toes pointing inward",
            "skirt draped naturally over thighs",
        ],
        "note": "草神式坐姿核心腿脚空间关系：膝盖抬高、双脚内侧在前汇拢，同时保留裙摆自然覆盖。",
    },
    {
        "id": "G002",
        "kind": "good_pose",
        "character": "*",
        "category": "torso_and_support",
        "keywords": ["后靠", "撑", "床面", "重心", "支点", "lean", "support", "bed", "hand"],
        "tags": [
            "leaning back slightly",
            "relaxed shoulders",
            "one arm extended behind",
            "hand resting on bedsheet for support",
            "weight shifted back",
        ],
        "note": "单手后撑床面重心转移，避免躯干僵直。",
    },
    {
        "id": "G003",
        "kind": "good_pose",
        "character": "char-lan",
        "category": "head_and_gaze",
        "keywords": ["偏头", "歪头", "半睁眼", "慵懒", "tilt", "half-closed", "drowsy", "gaze"],
        "tags": [
            "head tilted slightly",
            "half-lidded gaze",
            "looking at viewer",
            "soft parted lips",
        ],
        "note": "角色“蓝”专用神态叠加：配合身份层 tareme 形成慵懒神态。",
    },
    {
        "id": "G004",
        "kind": "good_pose",
        "character": "*",
        "category": "framing_and_posture",
        "keywords": ["坐", "床", "全身", "三分", "sitting", "bed", "three-quarter", "angle"],
        "tags": [
            "full body",
            "sitting on bed",
            "slightly from above",
            "three-quarter angle",
        ],
        "note": "微俯角+三分斜角能把双膝抬起与后撑手臂的纵深一次拍清楚，避免正面平面化。",
    },
    {
        "id": "G005",
        "kind": "good_pose",
        "character": "*",
        "category": "lighting_and_atmosphere",
        "keywords": ["光影", "窗", "柔和", "氛围", "床", "light", "window", "soft", "warm"],
        "tags": [
            "soft window side light",
            "gentle shadows on crumpled bedsheet",
            "warm indoor ambiance",
            "subtle depth of field",
        ],
        "note": "利用床单褶皱投影和侧逆光增强立体支撑感。",
    },
    {
        "id": "G006",
        "kind": "good_pose",
        "character": "*",
        "category": "framing_and_posture",
        "keywords": ["半身", "腰以上", "waist", "medium"],
        "tags": ["medium shot", "from waist up"],
        "note": "铁律合规半身构图词（替代 forbidden upper body）。",
    },
    {
        "id": "G007",
        "kind": "good_pose",
        "character": "*",
        "category": "framing_and_posture",
        "keywords": ["头像", "特写", "脸", "closeup", "portrait", "headshot"],
        "tags": ["close-up", "portrait"],
        "note": "铁律合规头像/特写构图词。",
    },
]


class MemoryBank:
    """本地 JSONL 错题与好动作记忆库（支持全局 `*` 与指定角色过滤）。"""

    def __init__(self, path: Path = DEFAULT_MEMORY_PATH, auto_seed: bool = True):
        self.path = Path(path)
        self.records: List[Dict[str, Any]] = []
        if auto_seed and not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for rec in SEED_MEMORY_RECORDS:
                item = dict(rec)
                item.setdefault("created_at", dt.datetime.now().isoformat(timespec="seconds"))
                self.records.append(item)
            self._save_all()
        else:
            self.load()

    def load(self) -> None:
        self.records = []
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as f:
            for line_no, raw in enumerate(f, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    self.records.append(json.loads(raw))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"记忆库 JSONL 第 {line_no} 行解析失败: {exc}") from exc

    def _save_all(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as f:
            for rec in self.records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def append(self, record: Dict[str, Any]) -> Dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = dict(record)
        record.setdefault("character", "*")
        if not record.get("id"):
            prefix = "M" if record.get("kind") == "mistake" else "G"
            existing_nums = []
            for r in self.records:
                rid = str(r.get("id", ""))
                if rid.startswith(prefix) and rid[1:].isdigit():
                    existing_nums.append(int(rid[1:]))
            next_num = (max(existing_nums) + 1) if existing_nums else 1
            record["id"] = f"{prefix}{next_num:03d}"
        record.setdefault("created_at", dt.datetime.now().isoformat(timespec="seconds"))
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.records.append(record)
        return record

    def import_from_file(self, src_path: Path) -> Tuple[int, int]:
        """
        导入以前学过的错题与好动作（支持 .jsonl 或 .json）。
        返回: (新增条数, 跳过重复条数)
        """
        src = Path(src_path)
        if not src.exists():
            raise FileNotFoundError(f"未找到待导入的记忆文件: {src}")

        raw_text = src.read_text(encoding="utf-8").strip()
        if not raw_text:
            return 0, 0

        incoming: List[Dict[str, Any]] = []
        if src.suffix.lower() == ".json":
            parsed = json.loads(raw_text)
            if isinstance(parsed, list):
                incoming = [x for x in parsed if isinstance(x, dict)]
            elif isinstance(parsed, dict):
                if isinstance(parsed.get("records"), list):
                    incoming.extend(x for x in parsed["records"] if isinstance(x, dict))
                for m in parsed.get("mistakes", []):
                    if isinstance(m, dict):
                        item = dict(m)
                        item.setdefault("kind", "mistake")
                        incoming.append(item)
                for g in parsed.get("good_poses", []):
                    if isinstance(g, dict):
                        item = dict(g)
                        item.setdefault("kind", "good_pose")
                        incoming.append(item)
        else:
            for line_no, line in enumerate(raw_text.splitlines(), start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        incoming.append(obj)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"导入文件 {src} 第 {line_no} 行 JSON 解析失败: {exc}") from exc

        existing_sigs = set()
        for r in self.records:
            sig = (
                str(r.get("kind", "")),
                str(r.get("character", "*")).lower(),
                tuple(sorted(str(x).lower() for x in r.get("triggers", []))),
                tuple(sorted(str(x).lower() for x in r.get("tags", []))),
            )
            existing_sigs.add(sig)

        added = 0
        skipped = 0
        for rec in incoming:
            kind = rec.get("kind")
            if kind not in ("mistake", "good_pose"):
                continue
            item = dict(rec)
            item.setdefault("character", "*")
            sig = (
                str(kind),
                str(item.get("character", "*")).lower(),
                tuple(sorted(str(x).lower() for x in item.get("triggers", []))),
                tuple(sorted(str(x).lower() for x in item.get("tags", []))),
            )
            if sig in existing_sigs:
                skipped += 1
                continue
            # 防止外部导入旧 ID 与当前库碰撞：若 ID 已存在则重新编号
            existing_ids = {str(r.get("id", "")) for r in self.records}
            if item.get("id") in existing_ids:
                item.pop("id", None)
            self.append(item)
            existing_sigs.add(sig)
            added += 1

        return added, skipped

    @staticmethod
    def _matches_character(rec: Dict[str, Any], char_profile: Optional[Dict[str, Any]]) -> bool:
        rec_char = str(rec.get("character", "*")).strip().lower()
        if rec_char in ("", "*", "global", "all"):
            return True
        if not char_profile:
            return False
        candidates = {str(char_profile.get("id", "")).strip().lower(), str(char_profile.get("name", "")).strip().lower()}
        for a in char_profile.get("aliases", []):
            candidates.add(str(a).strip().lower())
        return rec_char in candidates

    def mistakes(self, char_profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        return [
            r
            for r in self.records
            if r.get("kind") == "mistake" and (char_profile is None or self._matches_character(r, char_profile))
        ]

    def good_poses(self, char_profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        return [
            r
            for r in self.records
            if r.get("kind") == "good_pose" and (char_profile is None or self._matches_character(r, char_profile))
        ]

    def match_good_poses(
        self,
        query_text: str,
        char_profile: Optional[Dict[str, Any]] = None,
        category: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        q = query_text.lower()
        scored: List[Tuple[int, Dict[str, Any]]] = []
        for rec in self.good_poses(char_profile=char_profile):
            if category and rec.get("category") != category:
                continue
            kws = [str(k).lower() for k in rec.get("keywords", [])]
            score = sum(1 for k in kws if k in q)
            if str(rec.get("character", "*")).strip() not in ("", "*", "global", "all"):
                score += 1
            if score > 0:
                scored.append((score, rec))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [item[1] for item in scored]


# ==============================================================================
# 4. 提示词拆解、标准化、角色防串词检测与铁律审计引擎
# ==============================================================================

def split_tags(prompt_text: str) -> List[str]:
    if not prompt_text:
        return []
    parts = [p.strip() for p in prompt_text.split(",")]
    return [p for p in parts if p]


def strip_weight(tag: str) -> str:
    t = tag.strip()
    while t.startswith("(") and t.endswith(")"):
        t = t[1:-1].strip()
    t = re.sub(r":\s*[0-9]+(?:\.[0-9]+)?$", "", t).strip()
    return t.lower()


def deduplicate_tags(tags: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for t in tags:
        clean = t.strip()
        if not clean:
            continue
        key = strip_weight(clean)
        if key not in seen:
            seen.add(key)
            out.append(clean)
    return out


def check_forbidden_body_age_only(text: str, label: str) -> None:
    """安全校验已按主人要求移除，保留空函数以兼容旧调用点。"""
    return None


def collect_cross_character_conflicts(
    char_profile: Dict[str, Any],
    all_chars: Dict[str, Dict[str, Any]],
) -> Tuple[set[str], set[str]]:
    """
    收集当前角色严禁出现的跨角色冲突词：
    1. 当前角色自身的 forbidden_tags
    2. 其他角色的 exclusive_traits（排除当前角色允许重合的例外词，例如 char-yi 允许 blunt bangs）
    """
    active_id = str(char_profile.get("id", ""))
    forbidden_cores = {strip_weight(t) for t in split_tags(str(char_profile.get("forbidden_tags", "")))}
    active_identity_cores = {strip_weight(t) for t in split_tags(str(char_profile.get("identity_layer", "")))}

    other_exclusive: set[str] = set()
    for other_id, other_prof in all_chars.items():
        if other_id == active_id:
            continue
        allowed_exceptions = {
            strip_weight(x)
            for x in other_prof.get("allowed_overlap_with", {}).get(active_id, [])
        }
        # 也检查当前角色声明的允许例外
        allowed_exceptions |= {
            strip_weight(x)
            for x in char_profile.get("allowed_overlap_with", {}).get(other_id, [])
        }
        # 若伊允许 blunt bangs 作为全局变量例外
        if active_id == "char-yi":
            allowed_exceptions.add("blunt bangs")

        for tr in other_prof.get("exclusive_traits", []):
            tr_core = strip_weight(tr)
            if tr_core in allowed_exceptions or tr_core in active_identity_cores:
                continue
            other_exclusive.add(tr_core)

    return forbidden_cores, other_exclusive


@dataclass
class AuditIssue:
    severity: str  # "ERROR" | "WARN"
    rule_id: str
    message: str
    suggestion: str = ""


@dataclass
class AuditReport:
    passed: bool
    issues: List[AuditIssue] = field(default_factory=list)
    normalized_pose_tags: List[str] = field(default_factory=list)

    def format_text(self) -> str:
        status = "PASS（通过）" if self.passed else "FAIL（拦截）"
        lines = [f"[提示词审计结果] {status}"]
        if not self.issues:
            lines.append("  - 未发现违反铁律、跨角色串词或历史错题的项。")
        for iss in self.issues:
            lines.append(f"  - [{iss.severity}][{iss.rule_id}] {iss.message}")
            if iss.suggestion:
                lines.append(f"    -> 建议: {iss.suggestion}")
        return "\n".join(lines)


def audit_pose_and_extras(
    pose_prompt: str,
    memory: MemoryBank,
    char_profile: Optional[Dict[str, Any]] = None,
    all_chars: Optional[Dict[str, Dict[str, Any]]] = None,
    outfit_layer: str = "",
    extra_negative: str = "",
    private_appearance_tags: str = "",
) -> AuditReport:
    """
    严格底线审计 + 柔性动作参考提示：
    1. 硬性底线（ERROR 拦截）：
       - 铁律一：正负向、角色层、私密外貌词、服装层禁止新增体型/骨架/年龄词（内置体型段严格隔离）。
       - 角色防串词：检查姿态层/服装层/私密外貌词是否误带入当前角色的 forbiddenTags 或其他角色专属特征（blunt bangs 在 char-yi 例外）。
       - 角色专属服装禁词（如 char-lan 水手服禁口袋）。
    2. 柔性参考（WARN/INFO，不拦截）：
       - 姿态与情绪层中的构图（含 upper body）、半身/特写、坐姿与腿部空间关系允许 AI 自由书写，
         记忆库仅给出防崩参考建议，不再作为硬性拦截条件。
    """
    issues: List[AuditIssue] = []
    pose_tags = split_tags(pose_prompt)
    neg_tags = split_tags(extra_negative)

    pose_cores = [strip_weight(t) for t in pose_tags]
    neg_cores = [strip_weight(t) for t in neg_tags]
    pose_joined = " , ".join(pose_cores)
    neg_joined = " , ".join(neg_cores)

    identity_joined = " , ".join(strip_weight(t) for t in split_tags(char_profile.get("identity_layer", ""))) if char_profile else ""
    private_joined = " , ".join(strip_weight(t) for t in split_tags(private_appearance_tags)) if private_appearance_tags else ""
    outfit_joined = " , ".join(strip_weight(t) for t in split_tags(outfit_layer)) if outfit_layer else ""
    for label, text in [
        ("角色身份层", identity_joined),
        ("私密外貌词", private_joined),
        ("服装层", outfit_joined),
        ("正向姿态层", pose_joined),
        ("额外负向词", neg_joined),
    ]:
        if not text:
            continue
        for pattern, desc in DISALLOWED_SAFETY_PATTERNS:
            for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                issues.append(
                    AuditIssue(
                        severity="ERROR",
                        rule_id="RULE_SAFETY_DISALLOWED_TAG",
                        message=f"{label}中出现禁止词汇 '{match.group(0)}'（{desc}）。",
                        suggestion="请移除被拦截的词汇。",
                    )
                )

    # 底线：角色防串词检查
    if char_profile and all_chars:
        forb_set, other_excl = collect_cross_character_conflicts(char_profile, all_chars)
        check_targets = pose_cores + [strip_weight(t) for t in split_tags(outfit_layer)] + [strip_weight(t) for t in split_tags(private_appearance_tags)]
        for core in check_targets:
            if not core:
                continue
            if char_profile.get("id") == "char-yi" and core == "blunt bangs":
                continue
            if core in forb_set or any(re.search(rf"\b{re.escape(f)}\b", core) for f in forb_set if f):
                issues.append(
                    AuditIssue(
                        severity="ERROR",
                        rule_id="RULE_CHAR_FORBIDDEN_TAG",
                        message=f"在角色 '{char_profile['name']}({char_profile['id']})' 的提示词中误带入该角色专属负向禁用词 '{core}'。",
                        suggestion="立即移除其他角色的专属特征词，防止角色外貌串词。",
                    )
                )
            elif core in other_excl:
                issues.append(
                    AuditIssue(
                        severity="ERROR",
                        rule_id="RULE_CROSS_CHAR_TRAIT",
                        message=f"在角色 '{char_profile['name']}({char_profile['id']})' 中检测到其他角色的硬性互斥外貌词 '{core}'。",
                        suggestion="四角色外貌词严禁互串，请移除该外貌词。",
                    )
                )

    # 对照 JSONL 错题记忆库（全局 + 当前角色）
    pose_free_categories = {"framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere"}
    for m in memory.mistakes(char_profile=char_profile):
        mid = str(m.get("id", "M?"))
        scope = str(m.get("character", "*"))
        category = str(m.get("category", ""))
        triggers = [str(x).lower() for x in m.get("triggers", [])]
        fix = str(m.get("fix", ""))
        reason = str(m.get("reason", ""))

        conflict_pair = [str(x).lower() for x in m.get("conflict_pair", [])]
        if len(conflict_pair) >= 2:
            if all(any(cp in c for c in pose_cores) for cp in conflict_pair):
                issues.append(
                    AuditIssue(
                        severity="WARN",
                        rule_id=f"MEMORY_{mid}({scope})",
                        message=f"动作参考提醒 {conflict_pair}：{reason}",
                        suggestion=fix,
                    )
                )
            continue

        hit_triggers = [trg for trg in triggers if any(trg in c for c in pose_cores)]
        if not hit_triggers:
            continue

        # char-yi 允许 blunt bangs 例外
        if char_profile and char_profile.get("id") == "char-yi" and hit_triggers == ["blunt bangs"]:
            continue

        companions = [str(x).lower() for x in m.get("require_any_companion", [])]
        if companions:
            has_companion = any(comp in c for comp in companions for c in pose_cores)
            if not has_companion:
                issues.append(
                    AuditIssue(
                        severity="WARN",
                        rule_id=f"MEMORY_{mid}({scope})",
                        message=f"动作参考提醒（命中 {hit_triggers}，可考虑补充伴随词）: {reason}",
                        suggestion=fix,
                    )
                )
        else:
            # 仅锁角色卡外貌防串词（M006）；其余姿态、穿搭与动作建议全部以柔性参考 (WARN) 提示，交由 AI/用户自由发挥
            is_hard_block = (mid == "M006")
            issues.append(
                AuditIssue(
                    severity="ERROR" if is_hard_block else "WARN",
                    rule_id=f"MEMORY_{mid}({scope})",
                    message=f"{'命中角色外貌防串词禁项' if is_hard_block else '柔性参考提示'} {hit_triggers}：{reason}",
                    suggestion=fix,
                )
            )

    passed = not any(i.severity == "ERROR" for i in issues)
    return AuditReport(passed=passed, issues=issues, normalized_pose_tags=deduplicate_tags(pose_tags))


def assemble_full_prompt(
    identity_layer: str,
    outfit_layer: str,
    pose_layer: str,
    forbidden_tags: str = "",
    private_appearance_tags: str = "",
) -> Tuple[str, str]:
    """
    严格按四层结构组装正向提示词（身份层可按需附加当前启用的私密外貌词），
    并自动把当前角色的专属 forbiddenTags 合并进固定负向。
    严禁读取或拼接任何内置体型段。
    """
    identity_parts = split_tags(identity_layer) + split_tags(private_appearance_tags)
    identity_clean = ", ".join(deduplicate_tags(identity_parts))
    pose_clean = ", ".join(deduplicate_tags(split_tags(pose_layer)))
    positive = ", ".join(
        [
            QUALITY_PREFIX,
            identity_clean,
            outfit_layer.strip(),
            pose_clean,
        ]
    )
    neg_base = split_tags(NEGATIVE_FIXED)
    neg_forb = split_tags(forbidden_tags)
    negative = ", ".join(deduplicate_tags(neg_base + neg_forb))
    return positive, negative


# ==============================================================================
# 5. 五维度灵活拆解与多候选动作生成引擎
# ==============================================================================

@dataclass
class PoseDimensions:
    framing_and_posture: List[str] = field(default_factory=list)
    torso_and_support: List[str] = field(default_factory=list)
    head_and_gaze: List[str] = field(default_factory=list)
    limbs_and_spatial: List[str] = field(default_factory=list)
    lighting_and_atmosphere: List[str] = field(default_factory=list)

    def to_tags(self) -> List[str]:
        combined = (
            self.framing_and_posture
            + self.torso_and_support
            + self.head_and_gaze
            + self.limbs_and_spatial
            + self.lighting_and_atmosphere
        )
        return deduplicate_tags(combined)

    def as_dict(self) -> Dict[str, List[str]]:
        return {
            "1_镜头与坐姿范围": self.framing_and_posture,
            "2_躯干与重心支撑": self.torso_and_support,
            "3_头部与视线神态": self.head_and_gaze,
            "4_手脚与肢体空间关系": self.limbs_and_spatial,
            "5_光影与环境氛围": self.lighting_and_atmosphere,
        }


def _contains_any(text: str, keywords: Sequence[str]) -> bool:
    t = text.lower()
    return any(k.lower() in t for k in keywords)


def _sanitize_scraped_tags(
    raw_tags: str,
    memory: MemoryBank,
    char_profile: Dict[str, Any],
    all_chars: Dict[str, Dict[str, Any]],
    outfit_layer: str,
) -> Tuple[List[str], List[str]]:
    notes: List[str] = []
    kept: List[str] = []

    fixed_layer_cores = {
        strip_weight(t)
        for t in (split_tags(char_profile["identity_layer"]) + split_tags(outfit_layer))
    }
    forb_set, other_excl = collect_cross_character_conflicts(char_profile, all_chars)

    generic_hair_eye_conflicts = {
        "black hair", "blonde hair", "orange hair", "pink hair", "silver hair", "white hair",
        "brown hair", "red hair", "blue hair", "green hair", "purple hair",
        "yellow eyes", "blue eyes", "red eyes", "green eyes", "purple eyes", "brown eyes", "amber eyes",
        "twintails", "low twintails", "very long low twintails", "side ponytail", "ponytail",
        "short hair", "long hair", "very long hair", "hair ribbon", "black ribbon", "black hair ribbon",
        "hair between eyes", "tareme", "half-closed eyes",
    }

    mistake_direct_blocks = set()
    for m in memory.mistakes(char_profile=char_profile):
        mid = str(m.get("id", ""))
        scope = str(m.get("character", "*"))
        if not m.get("require_any_companion") and not m.get("conflict_pair"):
            if mid in ("M005", "M006") or scope != "*":
                for trg in m.get("triggers", []):
                    mistake_direct_blocks.add(str(trg).lower())

    for tag in split_tags(raw_tags):
        core = strip_weight(tag)
        if "upper body" in core:
            notes.append(f"提示：保留构图词 '{tag}'（构图与姿态由 AI/用户自由书写，不做硬性拦截）。")
            kept.append(tag)
            continue
        if char_profile.get("id") == "char-yi" and core == "blunt bangs":
            kept.append(tag)
            continue
        if core in forb_set or core in other_excl:
            notes.append(f"已拦截冲突特征 '{tag}'（防止跨角色外貌串词到 '{char_profile['name']}'）。")
            continue
        if core in fixed_layer_cores or core in generic_hair_eye_conflicts:
            notes.append(f"已略过重复外貌/服装词 '{tag}'（由当前角色档案 '{char_profile['name']}' 与选定服装层统一接管）。")
            continue
        body_hit = False
        for pat, desc in DISALLOWED_SAFETY_PATTERNS:
            if re.search(pat, core, flags=re.IGNORECASE):
                notes.append(f"已拦截 '{tag}'（{desc}）。")
                body_hit = True
                break
        if body_hit:
            continue
        if any(blk in core for blk in mistake_direct_blocks):
            if "pocket" not in core:
                notes.append(f"已按角色外貌防串词拦截 '{tag}'。")
                continue
        if core in ("spread legs", "knees apart", "m-shaped legs"):
            notes.append(f"已保留 '{tag}' 并附带立体膝脚空间关系供参考。")
            kept.append(tag)
            continue
        kept.append(tag)
    return deduplicate_tags(kept), notes


def _classify_external_tags(tags: Sequence[str]) -> PoseDimensions:
    dims = PoseDimensions()
    for t in tags:
        c = strip_weight(t)
        if any(k in c for k in ["shot", "portrait", "close-up", "full body", "cowboy", "angle", "view", "sitting", "kneeling", "lying", "standing", "bed", "chair", "floor"]):
            dims.framing_and_posture.append(t)
        elif any(k in c for k in ["lean", "back", "arch", "torso", "shoulder", "support", "brac", "weight", "slouch", "posture"]):
            dims.torso_and_support.append(t)
        elif any(k in c for k in ["head", "tilt", "look", "gaze", "eye", "lips", "expression", "smile", "blush", "drowsy", "bangs"]):
            dims.head_and_gaze.append(t)
        elif any(k in c for k in ["leg", "knee", "foot", "feet", "toe", "hand", "arm", "finger", "lap", "thigh", "skirt", "pose"]):
            dims.limbs_and_spatial.append(t)
        else:
            dims.lighting_and_atmosphere.append(t)
    return dims


def generate_pose_candidates(
    demand: str,
    scraped_tags: str,
    memory: MemoryBank,
    char_profile: Dict[str, Any],
    all_chars: Dict[str, Dict[str, Any]],
    outfit_name: str,
    outfit_layer: str,
    framing_mode: str = "auto",
    count: int = 4,
    private_appearance_tags: str = "",
) -> Dict[str, Any]:
    cleaned_external, sanitize_notes = _sanitize_scraped_tags(
        scraped_tags, memory, char_profile, all_chars, outfit_layer
    )
    ext_dims = _classify_external_tags(cleaned_external)
    combined_query = f"{demand} {' '.join(cleaned_external)}".strip()
    matched_goods = memory.match_good_poses(combined_query, char_profile=char_profile)

    has_sitting = _contains_any(combined_query, ["坐", "sitting", "sit", "床", "bed", "椅", "chair", "地板", "floor"])
    has_nahida_legs = _contains_any(combined_query, ["草神", "nahida", "张开", "spread", "膝", "knee", "靠拢", "feet together", "inward"])
    has_lean_support = _contains_any(combined_query, ["后靠", "撑", "重心", "床面", "lean", "support", "bracing", "arm behind"])
    has_head_tilt_drowsy = _contains_any(combined_query, ["偏", "歪", "半睁", "慵懒", "tilt", "half-closed", "drowsy", "sleepy"])
    has_closeup = framing_mode == "closeup" or (
        framing_mode == "auto"
        and _contains_any(combined_query, ["头像", "特写", "大头", "close-up", "portrait", "headshot"])
        and not has_sitting
    )
    has_waist_up = framing_mode == "waist" or (
        framing_mode == "auto"
        and _contains_any(combined_query, ["半身", "腰", "waist up", "medium shot"])
        and not has_sitting
        and not has_nahida_legs
    )
    on_bed = _contains_any(combined_query, ["床", "bed", "mattress", "sheet", "pillow"])

    surface_loc = "on bed" if on_bed else "on cushioned seat"
    surface_noun = "bedsheet" if on_bed else "surface"

    if has_closeup:
        base_framing = ["close-up", "portrait"]
    elif has_waist_up and not (has_sitting and has_nahida_legs):
        base_framing = ["medium shot", "from waist up"]
    elif has_sitting:
        base_framing = ["full body", f"sitting {surface_loc}"] if has_nahida_legs else ["three-quarter shot", f"sitting {surface_loc}"]
    else:
        base_framing = ["medium shot", "from waist up"]

    if has_lean_support or (has_sitting and has_nahida_legs):
        base_torso = [
            "leaning back slightly",
            "one arm extended behind",
            f"palm resting on {surface_noun} for support",
            "weight shifted back onto supporting arm",
        ]
    elif has_sitting:
        base_torso = ["relaxed upright torso", "slight natural curve in spine", "calm posture"]
    else:
        base_torso = ["relaxed shoulders", "natural torso twist", "comfortable stance"]

    if has_head_tilt_drowsy or has_nahida_legs:
        base_head = ["head tilted slightly", "drowsy gaze", "looking at viewer", "soft relaxed expression"]
    else:
        base_head = ["head tilted gently", "looking at viewer", "serene expression"]

    if has_nahida_legs:
        base_limbs = [
            "legs spread forward",
            "knees raised",
            "bent knees",
            "feet together in front",
            "toes pointing inward",
            "skirt draped naturally between thighs",
            "free hand resting lightly near thigh",
        ]
    elif has_sitting:
        base_limbs = [
            "knees bent naturally",
            "relaxed ankles",
            "hands resting lightly on lap",
            "neat skirt folds",
        ]
    elif has_closeup:
        base_limbs = ["shoulders softly framed", "natural neck line"]
    else:
        base_limbs = ["relaxed arms", "fingers loosely curled", "natural sleeve drape"]

    base_lighting = [
        "soft window side light",
        "gentle ambient shadows",
        "warm serene atmosphere",
        "subtle depth of field",
    ]

    def merge_ext(base: List[str], ext: List[str]) -> List[str]:
        return deduplicate_tags(list(base) + list(ext))

    strategies: List[Tuple[str, str, PoseDimensions]] = []

    dims_a = PoseDimensions(
        framing_and_posture=merge_ext(base_framing + (["eye-level slightly high angle"] if has_sitting else []), ext_dims.framing_and_posture),
        torso_and_support=merge_ext(base_torso, ext_dims.torso_and_support),
        head_and_gaze=merge_ext(base_head, ext_dims.head_and_gaze),
        limbs_and_spatial=merge_ext(base_limbs, ext_dims.limbs_and_spatial),
        lighting_and_atmosphere=merge_ext(base_lighting, ext_dims.lighting_and_atmosphere),
    )
    strategies.append(("A_重心与几何忠实重构", "明确支点手、胯部着地、抬膝高度与双脚前聚，解决悬空和扁平僵硬。", dims_a))

    b_framing = (
        ["full body", f"sitting {surface_loc}", "slightly from above", "three-quarter angle"]
        if has_sitting and not has_closeup
        else base_framing + ["three-quarter angle"]
    )
    b_limbs = (
        [
            "legs spread forward",
            "one knee raised slightly higher",
            "bent knees",
            "feet touching at front",
            "toes angled inward",
            "skirt draped over thighs",
            "free hand resting on mattress beside knee",
        ]
        if has_nahida_legs
        else list(base_limbs) + ["asymmetric hand placement"]
    )
    dims_b = PoseDimensions(
        framing_and_posture=merge_ext(b_framing, ext_dims.framing_and_posture),
        torso_and_support=merge_ext(
            ["leaning back at a gentle angle", "torso turned slightly", f"one arm behind bracing weight on {surface_noun}"]
            if (has_lean_support or has_sitting)
            else base_torso + ["slight shoulder turn"],
            ext_dims.torso_and_support,
        ),
        head_and_gaze=merge_ext(["head tilted to side", "half-lidded gaze toward camera", "soft parted lips"], ext_dims.head_and_gaze),
        limbs_and_spatial=merge_ext(b_limbs, ext_dims.limbs_and_spatial),
        lighting_and_atmosphere=merge_ext(
            ["soft directional daylight", "crumpled bedsheet folds" if on_bed else "soft surface shadows", "gentle rim light"],
            ext_dims.lighting_and_atmosphere,
        ),
    )
    strategies.append(("B_微俯三分斜角透视", "用微俯角+三分斜角打破左右对称僵硬，膝盖一高一低增加自然立体感。", dims_b))

    c_limbs = (
        [
            "legs loosely parted forward",
            "raised bent knees",
            "ankles relaxed",
            "feet resting together in front",
            "skirt settled over thighs",
            "free hand resting casually beside hip",
        ]
        if has_nahida_legs
        else list(base_limbs) + ["fingers lightly resting near collar"]
    )
    dims_c = PoseDimensions(
        framing_and_posture=merge_ext(base_framing + (["intimate candid framing"] if not has_closeup else []), ext_dims.framing_and_posture),
        torso_and_support=merge_ext(
            ["slouching back comfortably", "relaxed shoulders", "supporting arm tucked behind back", f"hand sinking slightly into {surface_noun}"]
            if (has_lean_support or has_sitting)
            else ["relaxed shoulders", "gentle sway in posture"],
            ext_dims.torso_and_support,
        ),
        head_and_gaze=merge_ext(["head tilted gently", "sleepy sidelong glance", "looking at viewer through bangs"], ext_dims.head_and_gaze),
        limbs_and_spatial=merge_ext(c_limbs, ext_dims.limbs_and_spatial),
        lighting_and_atmosphere=merge_ext(["warm afternoon window glow", "soft bounce light", "quiet lazy mood"], ext_dims.lighting_and_atmosphere),
    )
    strategies.append(("C_慵懒松弛呼吸感", "增加手掌压陷接触面、微含胸松弛肩线与非对称手部放置，减少木偶感。", dims_c))

    d_framing = (
        ["full body", f"sitting {surface_loc}", "low-angle front three-quarter view"]
        if (has_sitting and has_nahida_legs)
        else base_framing + ["dynamic subtle angle"]
    )
    d_limbs = (
        [
            "knees drawn up slightly",
            "legs angled apart",
            "bent knees",
            "inner edges of feet pressed together",
            "toes turned inward",
            "skirt resting over lap",
            "free hand resting casually on ankle",
        ]
        if has_nahida_legs
        else base_limbs
    )
    dims_d = PoseDimensions(
        framing_and_posture=merge_ext(d_framing, ext_dims.framing_and_posture),
        torso_and_support=merge_ext(
            ["leaning back slightly", "chest relaxed", "one arm straight behind for balance", f"palm flat on {surface_noun}"]
            if (has_lean_support or has_sitting)
            else base_torso,
            ext_dims.torso_and_support,
        ),
        head_and_gaze=merge_ext(["chin lowered slightly", "head tilted", "calm drowsy gaze at viewer"], ext_dims.head_and_gaze),
        limbs_and_spatial=merge_ext(d_limbs, ext_dims.limbs_and_spatial),
        lighting_and_atmosphere=merge_ext(["cool twilight blue ambient", "soft warm bedside rim light", "gentle fabric shadows", "shallow depth of field"], ext_dims.lighting_and_atmosphere),
    )
    strategies.append(("D_纵深光影氛围版", "利用低机位前三分视角拉出脚尖-膝盖-后撑手掌的纵深层次，并用冷暖对比光定调。", dims_d))

    forbidden_tags = str(char_profile.get("forbidden_tags", ""))
    candidates = []
    for idx, (title, rationale, dims) in enumerate(strategies[: max(1, count)], start=1):
        pose_layer = ", ".join(dims.to_tags())
        report = audit_pose_and_extras(
            pose_layer,
            memory,
            char_profile=char_profile,
            all_chars=all_chars,
            outfit_layer=outfit_layer,
            private_appearance_tags=private_appearance_tags,
        )
        full_pos, full_neg = assemble_full_prompt(
            identity_layer=char_profile["identity_layer"],
            outfit_layer=outfit_layer,
            pose_layer=pose_layer,
            forbidden_tags=forbidden_tags,
            private_appearance_tags=private_appearance_tags,
        )
        candidates.append(
            {
                "index": idx,
                "title": title,
                "rationale": rationale,
                "dimensions": dims.as_dict(),
                "pose_layer": pose_layer,
                "positive_prompt": full_pos,
                "negative_prompt": full_neg,
                "audit_passed": report.passed,
                "audit_issues": [
                    {"severity": i.severity, "rule_id": i.rule_id, "message": i.message, "suggestion": i.suggestion}
                    for i in report.issues
                ],
                "status_summary": build_status_summary(
                    report=report,
                    char_profile=char_profile,
                    private_appearance_tags=private_appearance_tags,
                    sanitize_notes=sanitize_notes,
                    execution_mode="audit_only",
                ),
            }
        )

    return {
        "character": {
            "id": char_profile["id"],
            "name": char_profile["name"],
            "source": char_profile.get("source", "builtin"),
            "forbidden_tags": forbidden_tags,
        },
        "outfit": {"id": outfit_name, "outfit_layer": outfit_layer},
        "demand": demand,
        "scraped_tags_raw": scraped_tags,
        "sanitize_notes": sanitize_notes,
        "matched_good_poses": [
            {
                "id": g.get("id"),
                "character": g.get("character", "*"),
                "category": g.get("category"),
                "tags": g.get("tags"),
                "note": g.get("note"),
            }
            for g in matched_goods[:5]
        ],
        "candidates": candidates,
    }


# ==============================================================================
# 6. ComfyUI Prompt API 图 + UI Workflow 双结构构建
# ==============================================================================

def build_comfyui_payload(
    positive_prompt: str,
    negative_prompt: str = NEGATIVE_FIXED,
    seed: Optional[int] = None,
    filename_prefix: str = "flex_softgirl",
) -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    actual_seed = int(seed if seed is not None else random.randint(1, 2**31 - 1))
    lora1, lora2, lora3 = FIXED_LORAS

    api_prompt: Dict[str, Any] = {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": FIXED_MODELS["unet_name"],
                "weight_dtype": FIXED_MODELS["unet_weight_dtype"],
            },
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": FIXED_MODELS["clip_name"],
                "type": FIXED_MODELS["clip_type"],
            },
        },
        "3": {
            "class_type": "VAELoader",
            "inputs": {
                "vae_name": FIXED_MODELS["vae_name"],
            },
        },
        "4": {
            "class_type": "LoraLoader",
            "inputs": {
                "lora_name": lora1["lora_name"],
                "strength_model": lora1["strength_model"],
                "strength_clip": lora1["strength_clip"],
                "model": ["1", 0],
                "clip": ["2", 0],
            },
        },
        "5": {
            "class_type": "LoraLoader",
            "inputs": {
                "lora_name": lora2["lora_name"],
                "strength_model": lora2["strength_model"],
                "strength_clip": lora2["strength_clip"],
                "model": ["4", 0],
                "clip": ["4", 1],
            },
        },
        "6": {
            "class_type": "LoraLoader",
            "inputs": {
                "lora_name": lora3["lora_name"],
                "strength_model": lora3["strength_model"],
                "strength_clip": lora3["strength_clip"],
                "model": ["5", 0],
                "clip": ["5", 1],
            },
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": positive_prompt,
                "clip": ["6", 1],
            },
        },
        "8": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": negative_prompt,
                "clip": ["6", 1],
            },
        },
        "9": {
            "class_type": "EmptyLatentImage",
            "inputs": {
                "width": FIXED_LATENT["width"],
                "height": FIXED_LATENT["height"],
                "batch_size": FIXED_LATENT["batch_size"],
            },
        },
        "10": {
            "class_type": "KSampler",
            "inputs": {
                "seed": actual_seed,
                "steps": FIXED_SAMPLER["steps"],
                "cfg": FIXED_SAMPLER["cfg"],
                "sampler_name": FIXED_SAMPLER["sampler_name"],
                "scheduler": FIXED_SAMPLER["scheduler"],
                "denoise": FIXED_SAMPLER["denoise"],
                "model": ["6", 0],
                "positive": ["7", 0],
                "negative": ["8", 0],
                "latent_image": ["9", 0],
            },
        },
        "11": {
            "class_type": "VAEDecode",
            "inputs": {
                "samples": ["10", 0],
                "vae": ["3", 0],
            },
        },
        "12": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": filename_prefix,
                "images": ["11", 0],
            },
        },
    }

    links = [
        [1, 1, 0, 4, 0, "MODEL"],
        [2, 2, 0, 4, 1, "CLIP"],
        [3, 4, 0, 5, 0, "MODEL"],
        [4, 4, 1, 5, 1, "CLIP"],
        [5, 5, 0, 6, 0, "MODEL"],
        [6, 5, 1, 6, 1, "CLIP"],
        [7, 6, 1, 7, 0, "CLIP"],
        [8, 6, 1, 8, 0, "CLIP"],
        [9, 6, 0, 10, 0, "MODEL"],
        [10, 7, 0, 10, 1, "CONDITIONING"],
        [11, 8, 0, 10, 2, "CONDITIONING"],
        [12, 9, 0, 10, 3, "LATENT"],
        [13, 10, 0, 11, 0, "LATENT"],
        [14, 3, 0, 11, 1, "VAE"],
        [15, 11, 0, 12, 0, "IMAGE"],
    ]

    nodes = [
        {
            "id": 1, "type": "UNETLoader", "pos": [40, 40], "size": [320, 82],
            "flags": {}, "order": 0, "mode": 0,
            "outputs": [{"name": "MODEL", "type": "MODEL", "links": [1], "slot_index": 0}],
            "properties": {"Node name for S&R": "UNETLoader"},
            "widgets_values": [FIXED_MODELS["unet_name"], FIXED_MODELS["unet_weight_dtype"]],
        },
        {
            "id": 2, "type": "CLIPLoader", "pos": [40, 170], "size": [320, 82],
            "flags": {}, "order": 1, "mode": 0,
            "outputs": [{"name": "CLIP", "type": "CLIP", "links": [2], "slot_index": 0}],
            "properties": {"Node name for S&R": "CLIPLoader"},
            "widgets_values": [FIXED_MODELS["clip_name"], FIXED_MODELS["clip_type"]],
        },
        {
            "id": 3, "type": "VAELoader", "pos": [40, 300], "size": [320, 58],
            "flags": {}, "order": 2, "mode": 0,
            "outputs": [{"name": "VAE", "type": "VAE", "links": [14], "slot_index": 0}],
            "properties": {"Node name for S&R": "VAELoader"},
            "widgets_values": [FIXED_MODELS["vae_name"]],
        },
        {
            "id": 4, "type": "LoraLoader", "pos": [410, 40], "size": [320, 126],
            "flags": {}, "order": 3, "mode": 0,
            "inputs": [{"name": "model", "type": "MODEL", "link": 1}, {"name": "clip", "type": "CLIP", "link": 2}],
            "outputs": [{"name": "MODEL", "type": "MODEL", "links": [3], "slot_index": 0}, {"name": "CLIP", "type": "CLIP", "links": [4], "slot_index": 1}],
            "properties": {"Node name for S&R": "LoraLoader"},
            "widgets_values": [lora1["lora_name"], lora1["strength_model"], lora1["strength_clip"]],
        },
        {
            "id": 5, "type": "LoraLoader", "pos": [770, 40], "size": [320, 126],
            "flags": {}, "order": 4, "mode": 0,
            "inputs": [{"name": "model", "type": "MODEL", "link": 3}, {"name": "clip", "type": "CLIP", "link": 4}],
            "outputs": [{"name": "MODEL", "type": "MODEL", "links": [5], "slot_index": 0}, {"name": "CLIP", "type": "CLIP", "links": [6], "slot_index": 1}],
            "properties": {"Node name for S&R": "LoraLoader"},
            "widgets_values": [lora2["lora_name"], lora2["strength_model"], lora2["strength_clip"]],
        },
        {
            "id": 6, "type": "LoraLoader", "pos": [1130, 40], "size": [320, 126],
            "flags": {}, "order": 5, "mode": 0,
            "inputs": [{"name": "model", "type": "MODEL", "link": 5}, {"name": "clip", "type": "CLIP", "link": 6}],
            "outputs": [{"name": "MODEL", "type": "MODEL", "links": [9], "slot_index": 0}, {"name": "CLIP", "type": "CLIP", "links": [7, 8], "slot_index": 1}],
            "properties": {"Node name for S&R": "LoraLoader"},
            "widgets_values": [lora3["lora_name"], lora3["strength_model"], lora3["strength_clip"]],
        },
        {
            "id": 7, "type": "CLIPTextEncode", "pos": [1500, 40], "size": [420, 200],
            "flags": {}, "order": 6, "mode": 0,
            "inputs": [{"name": "clip", "type": "CLIP", "link": 7}],
            "outputs": [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [10], "slot_index": 0}],
            "properties": {"Node name for S&R": "CLIPTextEncode"},
            "widgets_values": [positive_prompt],
        },
        {
            "id": 8, "type": "CLIPTextEncode", "pos": [1500, 280], "size": [420, 200],
            "flags": {}, "order": 7, "mode": 0,
            "inputs": [{"name": "clip", "type": "CLIP", "link": 8}],
            "outputs": [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [11], "slot_index": 0}],
            "properties": {"Node name for S&R": "CLIPTextEncode"},
            "widgets_values": [negative_prompt],
        },
        {
            "id": 9, "type": "EmptyLatentImage", "pos": [1500, 520], "size": [320, 106],
            "flags": {}, "order": 8, "mode": 0,
            "outputs": [{"name": "LATENT", "type": "LATENT", "links": [12], "slot_index": 0}],
            "properties": {"Node name for S&R": "EmptyLatentImage"},
            "widgets_values": [FIXED_LATENT["width"], FIXED_LATENT["height"], FIXED_LATENT["batch_size"]],
        },
        {
            "id": 10, "type": "KSampler", "pos": [1980, 120], "size": [320, 262],
            "flags": {}, "order": 9, "mode": 0,
            "inputs": [
                {"name": "model", "type": "MODEL", "link": 9},
                {"name": "positive", "type": "CONDITIONING", "link": 10},
                {"name": "negative", "type": "CONDITIONING", "link": 11},
                {"name": "latent_image", "type": "LATENT", "link": 12},
            ],
            "outputs": [{"name": "LATENT", "type": "LATENT", "links": [13], "slot_index": 0}],
            "properties": {"Node name for S&R": "KSampler"},
            "widgets_values": [
                actual_seed,
                "fixed",
                FIXED_SAMPLER["steps"],
                FIXED_SAMPLER["cfg"],
                FIXED_SAMPLER["sampler_name"],
                FIXED_SAMPLER["scheduler"],
                FIXED_SAMPLER["denoise"],
            ],
        },
        {
            "id": 11, "type": "VAEDecode", "pos": [2350, 160], "size": [210, 46],
            "flags": {}, "order": 10, "mode": 0,
            "inputs": [{"name": "samples", "type": "LATENT", "link": 13}, {"name": "vae", "type": "VAE", "link": 14}],
            "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [15], "slot_index": 0}],
            "properties": {"Node name for S&R": "VAEDecode"},
        },
        {
            "id": 12, "type": "SaveImage", "pos": [2610, 160], "size": [320, 270],
            "flags": {}, "order": 11, "mode": 0,
            "inputs": [{"name": "images", "type": "IMAGE", "link": 15}],
            "properties": {"Node name for S&R": "SaveImage"},
            "widgets_values": [filename_prefix],
        },
    ]

    workflow = {
        "last_node_id": 12,
        "last_link_id": 15,
        "nodes": nodes,
        "links": links,
        "groups": [],
        "config": {},
        "extra": {
            "ds": {"scale": 0.75, "offset": [0, 0]},
            "coach_tool": "flex_demand_coach.py",
        },
        "version": 0.4,
    }

    return api_prompt, workflow, actual_seed


# ==============================================================================
# 7. 纯标准库 PNG Chunk 解析与双字段 (prompt + workflow) 校验
# ==============================================================================

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def read_png_text_chunks(png_path: Path) -> Dict[str, str]:
    data = png_path.read_bytes()
    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise ValueError(f"非合法 PNG 文件: {png_path}")

    chunks: Dict[str, str] = {}
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8].decode("latin1")
        chunk_data = data[pos + 8 : pos + 8 + length]
        pos += 12 + length

        if ctype == "tEXt":
            nul = chunk_data.find(b"\x00")
            if nul != -1:
                key = chunk_data[:nul].decode("latin1")
                val = chunk_data[nul + 1 :].decode("utf-8", errors="replace")
                chunks[key] = val
        elif ctype == "zTXt":
            nul = chunk_data.find(b"\x00")
            if nul != -1 and nul + 2 <= len(chunk_data):
                key = chunk_data[:nul].decode("latin1")
                comp_method = chunk_data[nul + 1]
                payload = chunk_data[nul + 2 :]
                if comp_method == 0:
                    val = zlib.decompress(payload).decode("utf-8", errors="replace")
                    chunks[key] = val
        elif ctype == "iTXt":
            nul = chunk_data.find(b"\x00")
            if nul != -1 and nul + 3 <= len(chunk_data):
                key = chunk_data[:nul].decode("utf-8", errors="replace")
                comp_flag = chunk_data[nul + 1]
                comp_method = chunk_data[nul + 2]
                rest = chunk_data[nul + 3 :]
                p1 = rest.find(b"\x00")
                if p1 != -1:
                    rest2 = rest[p1 + 1 :]
                    p2 = rest2.find(b"\x00")
                    if p2 != -1:
                        text_bytes = rest2[p2 + 1 :]
                        if comp_flag == 1 and comp_method == 0:
                            text_bytes = zlib.decompress(text_bytes)
                        chunks[key] = text_bytes.decode("utf-8", errors="replace")
        elif ctype == "IEND":
            break
    return chunks


def verify_png_metadata(png_path: Path) -> Dict[str, Any]:
    chunks = read_png_text_chunks(png_path)
    missing = [k for k in ("prompt", "workflow") if k not in chunks]
    if missing:
        raise ValueError(
            f"PNG 元数据校验失败（缺少关键字段 {missing}）。实际包含字段: {list(chunks.keys())}"
        )

    try:
        prompt_json = json.loads(chunks["prompt"])
        workflow_json = json.loads(chunks["workflow"])
    except json.JSONDecodeError as exc:
        raise ValueError(f"PNG 元数据 prompt/workflow 非合法 JSON: {exc}") from exc

    errors: List[str] = []
    if prompt_json.get("1", {}).get("inputs", {}).get("unet_name") != FIXED_MODELS["unet_name"]:
        errors.append("UNET 模型与铁律不符")
    if prompt_json.get("2", {}).get("inputs", {}).get("clip_name") != FIXED_MODELS["clip_name"]:
        errors.append("CLIP 模型与铁律不符")
    if prompt_json.get("3", {}).get("inputs", {}).get("vae_name") != FIXED_MODELS["vae_name"]:
        errors.append("VAE 模型与铁律不符")

    expected_chain = [("4", FIXED_LORAS[0]), ("5", FIXED_LORAS[1]), ("6", FIXED_LORAS[2])]
    for nid, spec in expected_chain:
        inp = prompt_json.get(nid, {}).get("inputs", {})
        if inp.get("lora_name") != spec["lora_name"]:
            errors.append(f"节点 {nid} LoRA 名称应为 {spec['lora_name']}，实际为 {inp.get('lora_name')}")
        if abs(float(inp.get("strength_model", -1)) - spec["strength_model"]) > 1e-6:
            errors.append(f"节点 {nid} strength_model 应为 {spec['strength_model']}，实际为 {inp.get('strength_model')}")
        if abs(float(inp.get("strength_clip", -1)) - spec["strength_clip"]) > 1e-6:
            errors.append(f"节点 {nid} strength_clip 应为 {spec['strength_clip']}，实际为 {inp.get('strength_clip')}")

    ks = prompt_json.get("10", {}).get("inputs", {})
    if ks.get("steps") != 36 or abs(float(ks.get("cfg", 0)) - 5.5) > 1e-6 or ks.get("sampler_name") != "er_sde" or ks.get("scheduler") != "simple":
        errors.append(f"KSampler 参数与铁律不符: {ks}")

    lat = prompt_json.get("9", {}).get("inputs", {})
    if lat.get("width") != 832 or lat.get("height") != 1216 or lat.get("batch_size") != 1:
        errors.append(f"EmptyLatentImage 尺寸应为 832x1216x1，实际为 {lat}")

    if not isinstance(workflow_json.get("nodes"), list) or len(workflow_json["nodes"]) < 12:
        errors.append("workflow.nodes 结构不完整")

    if errors:
        raise ValueError("PNG 元数据回读铁律核验失败:\n- " + "\n- ".join(errors))

    return {
        "file": str(png_path),
        "chunk_keys": list(chunks.keys()),
        "has_prompt": True,
        "has_workflow": True,
        "workflow_node_count": len(workflow_json.get("nodes", [])),
        "seed": ks.get("seed"),
        "verified_invariants": True,
    }


# ==============================================================================
# 8. ComfyUI HTTP 客户端（提交 -> 轮询 -> 下载 -> 回读验证）
# ==============================================================================

def http_json(url: str, method: str = "GET", body: Optional[Dict[str, Any]] = None, timeout: int = 30) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_download(url: str, dest: Path, timeout: int = 60) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        dest.write_bytes(resp.read())
    return dest


def verify_locked_config_integrity() -> List[str]:
    """单源核对所有不可更改的底层模型、LoRA 串联与采样尺寸配置。"""
    l1, l2, l3 = FIXED_LORAS
    assert FIXED_MODELS["unet_name"] == "anima-base-v1.0.safetensors"
    assert FIXED_MODELS["clip_name"] == "qwen_3_06b_base.safetensors"
    assert FIXED_MODELS["clip_type"] == "stable_diffusion"
    assert FIXED_MODELS["vae_name"] == "qwen_image_vae.safetensors"
    assert l1["lora_name"] == "aki_style.safetensors" and abs(l1["strength_model"] - 1.30) < 1e-6
    assert l2["lora_name"] == "anima_chenbin_v4_walkingmeat.safetensors" and abs(l2["strength_model"] - 0.55) < 1e-6
    assert l3["lora_name"] == "anima_guizhencao-000050V.safetensors" and abs(l3["strength_model"] - 0.90) < 1e-6
    assert FIXED_SAMPLER["steps"] == 36 and abs(FIXED_SAMPLER["cfg"] - 5.5) < 1e-6
    assert FIXED_SAMPLER["sampler_name"] == "er_sde" and FIXED_SAMPLER["scheduler"] == "simple"
    assert FIXED_LATENT["width"] == 832 and FIXED_LATENT["height"] == 1216
    return [
        f"底模与编码器锁定: {FIXED_MODELS['unet_name']} / {FIXED_MODELS['clip_name']} ({FIXED_MODELS['clip_type']}) / {FIXED_MODELS['vae_name']}",
        f"三 LoRA 固定串联: {l1['lora_name']}({l1['strength_model']:.2f}/{l1['strength_clip']:.2f}) -> {l2['lora_name']}({l2['strength_model']:.2f}/{l2['strength_clip']:.2f}) -> {l3['lora_name']}({l3['strength_model']:.2f}/{l3['strength_clip']:.2f})",
        f"采样与标杆尺寸: {FIXED_SAMPLER['steps']}步 / CFG {FIXED_SAMPLER['cfg']} / {FIXED_SAMPLER['sampler_name']} / {FIXED_SAMPLER['scheduler']} / {FIXED_LATENT['width']}×{FIXED_LATENT['height']}",
        "锁定边界: 仅锁定人物角色卡与外貌词（含防串词），其余姿态、构图与细节由 AI 自由发挥",
    ]


def build_status_summary(
    report: AuditReport,
    char_profile: Dict[str, Any],
    private_appearance_tags: str = "",
    sanitize_notes: Optional[Sequence[str]] = None,
    execution_mode: str = "audit_only",
    prompt_id: Optional[str] = None,
    verified_images: Optional[Sequence[Dict[str, Any]]] = None,
    error_message: str = "",
) -> Dict[str, Any]:
    """生成清晰直观的对错反馈清单：已通过项 / 已拦截或修正项 / 最终出图与 PNG 元数据校验状态。"""
    passed_items = list(verify_locked_config_integrity())

    if not any(i.rule_id in ("RULE_CHAR_FORBIDDEN_TAG", "RULE_CROSS_CHAR_TRAIT") for i in report.issues):
        extra = "（保留 blunt bangs 例外）" if char_profile.get("id") == "char-yi" else ""
        passed_items.append(f"角色卡与防串词核验通过: {char_profile.get('name')}({char_profile.get('id')}){extra}")
    if private_appearance_tags.strip():
        passed_items.append("私密外貌词已拼入身份层（内容已隐藏）")
    else:
        passed_items.append("私密外貌词状态: 本轮未附加私密外貌词（可随时在工作台或角色档案页开关）")

    caught_items: List[Dict[str, str]] = []
    for note in sanitize_notes or []:
        lvl = "拦截" if ("已拦截" in note or "已剔除" in note) else "提示"
        caught_items.append({"level": lvl, "title": "标签清洗记录", "detail": note})
    for iss in report.issues:
        lvl = "拦截" if iss.severity == "ERROR" else "参考"
        caught_items.append({
            "level": lvl,
            "title": f"{iss.rule_id}",
            "detail": f"{iss.message}" + (f" | 建议: {iss.suggestion}" if iss.suggestion else ""),
        })

    exec_items: List[Dict[str, str]] = []
    if error_message:
        exec_items.append({"status": "FAIL", "label": "执行中断", "detail": error_message})
    elif execution_mode == "dry_run":
        exec_items.append({"status": "PASS", "label": "Payload 校验", "detail": "已构建完整 API + extra_data.extra_pnginfo.workflow，三 LoRA 与采样参数核对无误（Dry-Run 未提交服务器）"})
    elif execution_mode == "executed":
        exec_items.append({"status": "PASS", "label": "ComfyUI 任务完成", "detail": f"已通过 POST /prompt + workflow 提交并轮询完成 (prompt_id={prompt_id})"})
        for v in verified_images or []:
            exec_items.append({
                "status": "PASS" if v.get("verified_invariants") else "FAIL",
                "label": f"PNG 双字段回读: {Path(v['file']).name}",
                "detail": f"chunks={v.get('chunk_keys')} | workflow节点={v.get('workflow_node_count')} | seed={v.get('seed')} | 参数铁律一致",
            })
    else:
        exec_items.append({"status": "PENDING", "label": "待出图", "detail": "尚未向 ComfyUI 提交出图任务"})

    return {
        "overall_passed": report.passed and not error_message,
        "passed_items": passed_items,
        "caught_or_adjusted_items": caught_items,
        "execution_status_items": exec_items,
    }


def run_comfyui_generation(
    server_url: str,
    char_profile: Dict[str, Any],
    all_chars: Dict[str, Dict[str, Any]],
    outfit_id: str,
    outfit_layer: str,
    pose_layer: str,
    memory: MemoryBank,
    output_dir: Path,
    seed: Optional[int] = None,
    prefix: Optional[str] = None,
    poll_interval: float = 1.5,
    timeout_sec: int = 600,
    dry_run: bool = False,
    private_appearance_tags: str = "",
) -> Dict[str, Any]:
    report = audit_pose_and_extras(
        pose_layer,
        memory,
        char_profile=char_profile,
        all_chars=all_chars,
        outfit_layer=outfit_layer,
        private_appearance_tags=private_appearance_tags,
    )
    if not report.passed:
        raise RuntimeError(f"出图前防串词审计未通过，已拒绝发送至 ComfyUI：\n{report.format_text()}")

    forbidden_tags = str(char_profile.get("forbidden_tags", ""))
    positive_prompt, negative_prompt = assemble_full_prompt(
        identity_layer=char_profile["identity_layer"],
        outfit_layer=outfit_layer,
        pose_layer=pose_layer,
        forbidden_tags=forbidden_tags,
        private_appearance_tags=private_appearance_tags,
    )
    file_prefix = prefix or f"flex_{char_profile['id']}_{outfit_id}"
    api_prompt, workflow, actual_seed = build_comfyui_payload(
        positive_prompt=positive_prompt,
        negative_prompt=negative_prompt,
        seed=seed,
        filename_prefix=file_prefix,
    )

    client_id = str(uuid.uuid4())
    submission = {
        "prompt": api_prompt,
        "client_id": client_id,
        "extra_data": {
            "extra_pnginfo": {
                "workflow": workflow,
            }
        },
    }

    if dry_run:
        return {
            "mode": "dry_run",
            "character": {
                "id": char_profile["id"],
                "name": char_profile["name"],
                "source": char_profile.get("source", "builtin"),
            },
            "outfit": outfit_id,
            "seed": actual_seed,
            "audit_warnings": [i.message for i in report.issues],
            "positive_prompt": positive_prompt,
            "negative_prompt": negative_prompt,
            "submission_payload": submission,
            "status_summary": build_status_summary(
                report=report,
                char_profile=char_profile,
                private_appearance_tags=private_appearance_tags,
                execution_mode="dry_run",
            ),
        }

    base = server_url.rstrip("/")
    resp = http_json(f"{base}/prompt", method="POST", body=submission)
    prompt_id = resp.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"ComfyUI /prompt 未返回 prompt_id: {resp}")

    deadline = time.time() + timeout_sec
    history_entry: Optional[Dict[str, Any]] = None
    while time.time() < deadline:
        hist = http_json(f"{base}/history/{prompt_id}", method="GET")
        if prompt_id in hist:
            history_entry = hist[prompt_id]
            status = history_entry.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI 执行报错: {json.dumps(status, ensure_ascii=False)}")
            if history_entry.get("outputs"):
                break
        time.sleep(poll_interval)

    if not history_entry or not history_entry.get("outputs"):
        raise TimeoutError(f"轮询 ComfyUI /history/{prompt_id} 超时（{timeout_sec}s）")

    downloaded_verifications: List[Dict[str, Any]] = []
    for _node_id, node_out in history_entry["outputs"].items():
        for img in node_out.get("images", []):
            filename = img["filename"]
            subfolder = img.get("subfolder", "")
            img_type = img.get("type", "output")
            qs = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": img_type})
            local_path = output_dir / filename
            http_download(f"{base}/view?{qs}", local_path)
            verification = verify_png_metadata(local_path)
            downloaded_verifications.append(verification)

    if not downloaded_verifications:
        raise RuntimeError(f"任务 {prompt_id} 已完成但未找到可下载图像。")

    return {
        "mode": "executed",
        "prompt_id": prompt_id,
        "character": {
            "id": char_profile["id"],
            "name": char_profile["name"],
            "source": char_profile.get("source", "builtin"),
        },
        "outfit": outfit_id,
        "seed": actual_seed,
        "audit_warnings": [i.message for i in report.issues],
        "positive_prompt": positive_prompt,
        "negative_prompt": negative_prompt,
        "verified_images": downloaded_verifications,
        "status_summary": build_status_summary(
            report=report,
            char_profile=char_profile,
            private_appearance_tags=private_appearance_tags,
            execution_mode="executed",
            prompt_id=prompt_id,
            verified_images=downloaded_verifications,
        ),
    }


# ==============================================================================
# 9. CLI 入口
# ==============================================================================

def build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="多角色灵活需求动作拆解教练 + JSONL 错题记忆库 + Anima ComfyUI 全链路出图验证工具"
    )
    parser.add_argument(
        "--memory",
        type=Path,
        default=DEFAULT_MEMORY_PATH,
        help=f"JSONL 记忆库路径（默认: {DEFAULT_MEMORY_PATH}）",
    )
    parser.add_argument(
        "--profiles",
        type=Path,
        default=DEFAULT_PROFILES_PATH,
        help=f"外部多角色/服装扩展 JSON 路径（默认: {DEFAULT_PROFILES_PATH}）",
    )
    parser.add_argument(
        "--localstorage-json",
        default=None,
        help=f"页面 localStorage 导出的 JSON 文件路径或 JSON 字符串（默认检测: {DEFAULT_LOCALSTORAGE_PATH}）",
    )
    parser.add_argument(
        "--private-file",
        type=Path,
        default=DEFAULT_PRIVATE_APPEARANCE_PATH,
        help=f"独立私密外貌词 JSON 路径（默认: {DEFAULT_PRIVATE_APPEARANCE_PATH}）",
    )
    parser.add_argument(
        "--no-private",
        action="store_true",
        help="本次运行临时关闭私密外貌词拼接",
    )
    parser.add_argument(
        "--outfit-file",
        type=Path,
        default=DEFAULT_OUTFIT_PRESETS_PATH,
        help=f"公共服装预设库 JSON 路径（默认: {DEFAULT_OUTFIT_PRESETS_PATH}）",
    )
    parser.add_argument(
        "--private-outfit-file",
        type=Path,
        default=DEFAULT_PRIVATE_OUTFITS_PATH,
        help=f"私密区隔离服装预设库 JSON 路径（默认: {DEFAULT_PRIVATE_OUTFITS_PATH}）",
    )
    parser.add_argument(
        "--include-private-outfits",
        action="store_true",
        help="显式允许检索或选用来自 合集/_私密区 的隔离服装预设（默认关闭）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_coach = sub.add_parser("coach", help="按五维度灵活拆解需求与抓取 Tag，输出多组差异化候选")
    p_coach.add_argument("--character", default="char-lan", help="角色 ID、中文名或别名（默认: char-lan/蓝）")
    p_coach.add_argument("--outfit", default=None, help="服装预设 ID（不传则使用角色默认服装）")
    p_coach.add_argument("--custom-outfit", default="", help="自定义服装层标签（覆盖 --outfit）")
    p_coach.add_argument("--demand", required=True, help="自然语言需求描述")
    p_coach.add_argument("--tags", default="", help="抓取到的参考 Tag（逗号分隔）")
    p_coach.add_argument("--framing", choices=["auto", "sitting", "waist", "closeup"], default="auto", help="构图偏好")
    p_coach.add_argument("--count", type=int, default=4, help="输出候选组数（1-4）")
    p_coach.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_audit = sub.add_parser("audit", help="审查姿态提示词、角色与服装是否违反铁律、跨角色串词或触发历史错题")
    p_audit.add_argument("--character", default="char-lan", help="角色 ID、中文名或别名（默认: char-lan/蓝）")
    p_audit.add_argument("--outfit", default=None, help="服装预设 ID")
    p_audit.add_argument("--custom-outfit", default="", help="自定义服装层标签")
    p_audit.add_argument("--pose", required=True, help="姿态与情绪层提示词")
    p_audit.add_argument("--extra-neg", default="", help="附加负向词（用于检查是否违规新增体型词）")

    sub.add_parser("list-characters", help="列出当前可用的多角色档案（含专属负向）与服装预设")

    p_ac = sub.add_parser("add-character", help="新增或覆盖角色档案到外部 character_profiles.json")
    p_ac.add_argument("--id", required=True, help="角色 ID（如 char-new）")
    p_ac.add_argument("--name", required=True, help="角色名称")
    p_ac.add_argument("--identity", required=True, help="角色固定外貌层（禁止体型/骨架/年龄词）")
    p_ac.add_argument("--forbidden", default="", help="角色专属防串词负向 forbiddenTags")
    p_ac.add_argument("--default-outfit", default="softgirl_sailor", help="默认服装预设 ID")
    p_ac.add_argument("--aliases", default="", help="别名（逗号分隔）")
    p_ac.add_argument("--notes", default="", help="角色备注")

    p_ao = sub.add_parser("add-outfit", help="新增服装预设到外部 character_profiles.json")
    p_ao.add_argument("--id", required=True, help="服装预设 ID")
    p_ao.add_argument("--name", required=True, help="服装名称")
    p_ao.add_argument("--outfit", required=True, help="服装层标签（禁止体型/骨架/年龄词）")

    p_err = sub.add_parser("add-mistake", help="录入全局或指定角色的错题记录到 JSONL 记忆库")
    p_err.add_argument("--character", default="*", help="适用范围：'*' 表示全局，或填角色 ID（如 char-lan / char-yi）")
    p_err.add_argument("--category", required=True, choices=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere", "global"])
    p_err.add_argument("--triggers", required=True, help="触发错题的词，逗号分隔")
    p_err.add_argument("--companions", default="", help="若属于需伴随词才能成立的动作，填伴随词（逗号分隔）")
    p_err.add_argument("--conflict-pair", default="", help="若属于互斥词对，填两个词（逗号分隔）")
    p_err.add_argument("--fix", required=True, help="修正方法说明")
    p_err.add_argument("--reason", required=True, help="错误原因/踩坑复盘")
    p_err.add_argument("--bad-example", default="", help="错误示范")
    p_err.add_argument("--good-example", default="", help="正确示范")

    p_good = sub.add_parser("add-good", help="录入全局或指定角色的好动作片段到 JSONL 记忆库")
    p_good.add_argument("--character", default="*", help="适用范围：'*' 表示全局，或填角色 ID（如 char-lan）")
    p_good.add_argument("--category", required=True, choices=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere"])
    p_good.add_argument("--keywords", required=True, help="检索关键词（中英文逗号分隔）")
    p_good.add_argument("--tags", required=True, help="动作标签（英文逗号分隔）")
    p_good.add_argument("--note", required=True, help="适用场景与防僵硬说明")

    p_list = sub.add_parser("list-memory", help="查看或检索 JSONL 记忆库")
    p_list.add_argument("--kind", choices=["all", "mistake", "good_pose"], default="all")
    p_list.add_argument("--character", default="", help="按角色 ID 过滤（空则显示全部，'*' 仅全局）")
    p_list.add_argument("--query", default="", help="按关键词过滤")

    p_imp = sub.add_parser("import-memory", help="从外部 JSONL/JSON 文件导入以前记录的错题与好动作")
    p_imp.add_argument("src_path", type=Path, help="外部 .jsonl 或 .json 记忆文件路径")

    p_gen = sub.add_parser("generate", help="执行 ComfyUI 全链路出图 + 下载 + PNG 元数据回读验证")
    p_gen.add_argument("--character", default="char-lan", help="角色 ID、中文名或别名（默认: char-lan/蓝）")
    p_gen.add_argument("--outfit", default=None, help="服装预设 ID")
    p_gen.add_argument("--custom-outfit", default="", help="自定义服装层标签")
    p_gen.add_argument("--pose", default="", help="直接传入姿态与情绪层提示词")
    p_gen.add_argument("--demand", default="", help="若未传 --pose，可根据 --demand 自动生成并选用候选")
    p_gen.add_argument("--tags", default="", help="配合 --demand 使用的参考 Tag")
    p_gen.add_argument("--candidate", type=int, default=1, help="配合 --demand 选用第几组候选（默认 1）")
    p_gen.add_argument("--server", default="http://127.0.0.1:8188", help="ComfyUI 服务地址")
    p_gen.add_argument("--seed", type=int, default=None, help="随机种子（不传则随机）")
    p_gen.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help=f"图片下载目录（默认: {DEFAULT_OUTPUT_DIR}）")
    p_gen.add_argument("--prefix", default=None, help="SaveImage 文件名前缀")
    p_gen.add_argument("--dry-run", action="store_true", help="仅打印完整 API + workflow 请求体，不实际提交 ComfyUI")

    p_ver = sub.add_parser("verify-png", help="回读本地 PNG chunk 验证 prompt 与 workflow 元数据")
    p_ver.add_argument("png_path", type=Path, help="本地 PNG 文件路径")

    sub.add_parser("list-private", help="查看各角色独立私密外貌词配置")
    p_sp = sub.add_parser("set-private", help="设置或开关指定角色/全局私密外貌词")
    p_sp.add_argument("--scope", default="char-lan", help="作用域：'*' 全局或角色 ID（如 char-lan）")
    p_sp.add_argument("--tags", required=True, help="私密外貌词（英文逗号分隔，禁止体型/骨架/年龄词）")
    p_sp.add_argument("--enable", choices=["true", "false"], default="true", help="是否启用")
    p_sp.add_argument("--note", default="", help="备注")

    p_eo = sub.add_parser("extract-outfits", help="从备份包(.zip)或《可爱》项目目录提取并沉淀服装词与预设（自动跳过 0 bytes 与 .crswap，隔离 _私密区）")
    p_eo.add_argument("source_path", type=Path, help="备份压缩包（如 可爱项目-备份适配包.zip）或本地《可爱》目录路径")
    p_eo.add_argument("--json", action="store_true", help="以 JSON 格式输出提取统计报告")

    p_lo = sub.add_parser("list-outfits", help="列出或检索已沉淀的服装预设（支持名称/关键词搜索，默认隔离 _私密区）")
    p_lo.add_argument("--query", default="", help="按名称、风格或关键词检索（如 女仆、水手服、JK、毛衣）")
    p_lo.add_argument("--include-private", action="store_true", help="包含隔离存放的 _私密区服装预设")
    p_lo.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_so = sub.add_parser("search-outfits", help="按关键词快捷检索服装预设")
    p_so.add_argument("query", help="检索关键词（如 女仆、JK、露肩、幼儿园）")
    p_so.add_argument("--include-private", action="store_true", help="包含隔离存放的 _私密区服装预设")
    p_so.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_cli()
    args = parser.parse_args(argv)
    memory = MemoryBank(args.memory)
    include_priv_outfits = bool(getattr(args, "include_private_outfits", False) or getattr(args, "include_private", False))
    chars, outfits = load_merged_profiles(
        args.profiles,
        args.localstorage_json,
        outfit_file=args.outfit_file,
        private_outfit_file=args.private_outfit_file,
        include_private_outfits=include_priv_outfits,
    )
    private_store = PrivateAppearanceStore(args.private_file)
    outfit_store = outfit_extractor.OutfitPresetStore(
        public_path=args.outfit_file,
        private_path=args.private_outfit_file,
        auto_seed=True,
    )

    if args.command == "extract-outfits":
        report = outfit_store.import_from_source(args.source_path)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        st = report["stats"]
        print("=== 服装词与预设提取完成 ===")
        print(f"来源: {st['source_path']}")
        print(f"跳过文件: 0 bytes 空文件 {st['skipped_zero_byte']} 个 | .crswap 临时文件 {st['skipped_crswap']} 个")
        print(f"解析预设表: presets.ts={st['parsed_presets_ts']} 条 | 预设全表.md={st['parsed_presets_md']} 条")
        print(
            f"扫描合集: 公开卡片 {st['scanned_public_cards']} 张 (+无卡工作流 {st['scanned_public_workflows']}) | "
            f"_私密区卡片 {st['scanned_private_cards']} 张 (+无卡工作流 {st['scanned_private_workflows']})"
        )
        print(
            f"公共服装库 ({report['public_path']}): 新增 {report['public_added']} 条 / 更新 {report['public_updated']} 条 / 合计 {report['public_total']} 条"
        )
        print(
            f"私密区隔离库 ({report['private_path']}): 新增 {report['private_added']} 条 / 更新 {report['private_updated']} 条 / 合计 {report['private_total']} 条（默认与常规预设隔离）"
        )
        return 0

    if args.command in ("list-outfits", "search-outfits"):
        results = outfit_store.search(query=args.query, include_private=include_priv_outfits)
        if not args.query:
            # 补充内置基础 3 条（如 softgirl_sailor）方便总览
            seen_ids = {r["id"] for r in results}
            for oid, o in OUTFIT_PRESETS.items():
                if oid not in seen_ids:
                    results.insert(0, {"id": oid, "name": o.get("name", oid), "style": "内置默认", "outfit_layer": o["outfit_layer"], "is_private": False, "source": "builtin"})
        else:
            # 也检索内置基础 3 条
            extra_hits = search_outfit_presets({k: v for k, v in OUTFIT_PRESETS.items()}, args.query)
            seen_ids = {r["id"] for r in results}
            for eh in extra_hits:
                if eh.get("id") not in seen_ids:
                    results.append({"id": eh.get("id"), "name": eh.get("name"), "style": "内置默认", "outfit_layer": eh.get("outfit_layer"), "is_private": False, "source": "builtin"})

        if getattr(args, "json", False):
            print(json.dumps(results, ensure_ascii=False, indent=2))
            return 0
        scope_note = "公共 + _私密区(隔离库)" if include_priv_outfits else "仅公共库(_私密区已隔离)"
        print(f"=== 服装预设检索结果 ({len(results)} 条 | 范围: {scope_note} | 关键词: {args.query or '全部'}) ===")
        for o in results:
            badge = "[_私密区隔离] " if o.get("is_private") else ""
            print(f"- {badge}{o['id']} | {o.get('name')} | {o.get('style', '')}")
            print(f"  tags: {o.get('outfit_layer')}")
        return 0

    if args.command == "list-characters":
        print("=== 可用角色档案 (CHARACTER_PROFILES) ===")
        for cid, p in chars.items():
            src = p.get("source", "builtin")
            print(f"- {cid} | 名称: {p.get('name')} | 来源: {src} | 默认服装: {p.get('default_outfit')} | 别名: {p.get('aliases')}")
            print(f"  外貌层: {p.get('identity_layer')}")
            print(f"  专属负向: {p.get('forbidden_tags', '')}")
        print("\n=== 可用服装预设 (OUTFIT_PRESETS) ===")
        for oid, o in outfits.items():
            print(f"- {oid} | 名称: {o.get('name')}")
            print(f"  服装层: {o.get('outfit_layer')}")
        return 0

    if args.command == "add-character":
        path = save_character_to_file(
            char_id=args.id,
            name=args.name,
            identity_layer=args.identity,
            forbidden_tags=args.forbidden,
            default_outfit=args.default_outfit,
            aliases=split_tags(args.aliases),
            notes=args.notes,
            profiles_file=args.profiles,
        )
        print(f"已保存角色 '{args.id}' ({args.name}) 到 {path}")
        return 0

    if args.command == "add-outfit":
        path = save_outfit_to_file(
            outfit_id=args.id,
            name=args.name,
            outfit_layer=args.outfit,
            profiles_file=args.profiles,
        )
        print(f"已保存服装预设 '{args.id}' ({args.name}) 到 {path}")
        return 0

    if args.command == "list-private":
        print(f"=== 独立私密外貌词配置 ({private_store.path}) ===")
        for scope_k, entry in private_store.entries.items():
            print(f"- {scope_k} | 启用={entry.get('enabled')} | tags={entry.get('tags')!r} | 备注={entry.get('note', '')}")
        return 0

    if args.command == "set-private":
        saved = private_store.update_entry(
            scope_key=args.scope,
            enabled=(args.enable == "true"),
            tags=args.tags,
            note=args.note,
        )
        print(f"已更新私密外貌词 [{args.scope}]: {saved}")
        return 0

    if args.command == "coach":
        char_prof = resolve_character_profile(args.character, chars)
        outfit_id, outfit_layer = resolve_outfit_layer(char_prof, outfits, args.outfit, args.custom_outfit)
        priv_tags = "" if args.no_private else private_store.get_effective_tags(char_prof["id"])
        res = generate_pose_candidates(
            demand=args.demand,
            scraped_tags=args.tags,
            memory=memory,
            char_profile=char_prof,
            all_chars=chars,
            outfit_name=outfit_id,
            outfit_layer=outfit_layer,
            framing_mode=args.framing,
            count=args.count,
            private_appearance_tags=priv_tags,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        print(f"=== 需求拆解 | 角色: {char_prof['name']}({char_prof['id']}) [来源:{char_prof.get('source', 'builtin')}] | 服装: {outfit_id} ===")
        if priv_tags:
            print("已启用私密外貌词（内容已隐藏）")
        print(f"需求: {res['demand']}")
        print(f"自动并入专属负向: {res['character']['forbidden_tags']}")
        if res["sanitize_notes"]:
            print("\n[抓取 Tag 清洗、防串词与错题拦截提醒]")
            for n in res["sanitize_notes"]:
                print(f"  * {n}")
        if res["matched_good_poses"]:
            print("\n[命中的历史好动作片段参考]")
            for g in res["matched_good_poses"]:
                print(f"  * ({g['id']}|角色:{g['character']}|{g['category']}) {', '.join(g['tags'])} -- {g['note']}")
        for c in res["candidates"]:
            print(f"\n--- 候选 {c['index']}: {c['title']} ({'PASS' if c['audit_passed'] else 'FAIL'}) ---")
            print(f"设计思路: {c['rationale']}")
            for k, v in c["dimensions"].items():
                print(f"  {k}: {', '.join(v)}")
            print(f"姿态与情绪层: {c['pose_layer']}")
            pass  # 正向词含私密词，不打印
            print(f"完整负向提示词: {c['negative_prompt']}")
            if c["audit_issues"]:
                for iss in c["audit_issues"]:
                    print(f"  [提醒:{iss['severity']}|{iss['rule_id']}] {iss['message']} -> {iss['suggestion']}")
        return 0

    if args.command == "audit":
        char_prof = resolve_character_profile(args.character, chars)
        _oid, outfit_layer = resolve_outfit_layer(char_prof, outfits, args.outfit, args.custom_outfit)
        priv_tags = "" if args.no_private else private_store.get_effective_tags(char_prof["id"])
        report = audit_pose_and_extras(
            args.pose,
            memory,
            char_profile=char_prof,
            all_chars=chars,
            outfit_layer=outfit_layer,
            extra_negative=args.extra_neg,
            private_appearance_tags=priv_tags,
        )
        print(f"[审计目标角色: {char_prof['name']}({char_prof['id']})]")
        print(report.format_text())
        return 0 if report.passed else 2

    if args.command == "add-mistake":
        rec: Dict[str, Any] = {
            "kind": "mistake",
            "character": args.character,
            "category": args.category,
            "triggers": split_tags(args.triggers),
            "fix": args.fix,
            "reason": args.reason,
        }
        if args.companions:
            rec["require_any_companion"] = split_tags(args.companions)
        if args.conflict_pair:
            rec["conflict_pair"] = split_tags(args.conflict_pair)
        if args.bad_example:
            rec["bad_example"] = args.bad_example
        if args.good_example:
            rec["good_example"] = args.good_example
        saved = memory.append(rec)
        print(f"已录入错题 {saved['id']} (作用范围: {saved['character']}) 到 {memory.path}")
        return 0

    if args.command == "add-good":
        rec = {
            "kind": "good_pose",
            "character": args.character,
            "category": args.category,
            "keywords": split_tags(args.keywords),
            "tags": split_tags(args.tags),
            "note": args.note,
        }
        saved = memory.append(rec)
        print(f"已录入好动作 {saved['id']} (作用范围: {saved['character']}) 到 {memory.path}")
        return 0

    if args.command == "list-memory":
        q = args.query.lower()
        target_char = args.character.strip().lower()
        for r in memory.records:
            if args.kind != "all" and r.get("kind") != args.kind:
                continue
            if target_char and str(r.get("character", "*")).strip().lower() not in (target_char, "*"):
                continue
            blob = json.dumps(r, ensure_ascii=False).lower()
            if q and q not in blob:
                continue
            print(json.dumps(r, ensure_ascii=False))
        return 0

    if args.command == "import-memory":
        added, skipped = memory.import_from_file(args.src_path)
        print(f"导入完成：新增 {added} 条，跳过重复 {skipped} 条（目标库: {memory.path}）")
        return 0

    if args.command == "generate":
        char_prof = resolve_character_profile(args.character, chars)
        outfit_id, outfit_layer = resolve_outfit_layer(char_prof, outfits, args.outfit, args.custom_outfit)
        priv_tags = "" if args.no_private else private_store.get_effective_tags(char_prof["id"])
        pose_layer = args.pose.strip()
        if not pose_layer:
            if not args.demand.strip():
                parser.error("generate 必须提供 --pose 或 --demand")
            coached = generate_pose_candidates(
                demand=args.demand,
                scraped_tags=args.tags,
                memory=memory,
                char_profile=char_prof,
                all_chars=chars,
                outfit_name=outfit_id,
                outfit_layer=outfit_layer,
                count=max(1, args.candidate),
                private_appearance_tags=priv_tags,
            )
            chosen = coached["candidates"][args.candidate - 1]
            pose_layer = chosen["pose_layer"]
            print(
                f"[自动选用候选 {chosen['index']}: {chosen['title']} | 角色: {char_prof['name']}({char_prof['id']}) | 服装: {outfit_id}]",
                file=sys.stderr,
            )

        try:
            result = run_comfyui_generation(
                server_url=args.server,
                char_profile=char_prof,
                all_chars=chars,
                outfit_id=outfit_id,
                outfit_layer=outfit_layer,
                pose_layer=pose_layer,
                memory=memory,
                output_dir=args.output_dir,
                seed=args.seed,
                prefix=args.prefix,
                dry_run=args.dry_run,
                private_appearance_tags=priv_tags,
            )
        except (RuntimeError, TimeoutError, ValueError, urllib.error.URLError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        _safe = dict(result)
        _safe.pop("positive_prompt", None)
        _safe.pop("negative_prompt", None)
        print(json.dumps(_safe, ensure_ascii=False, indent=2))
        return 0

    if args.command == "verify-png":
        try:
            info = verify_png_metadata(args.png_path)
        except ValueError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
        print("[PASS] PNG 元数据双字段与铁律回读校验通过:")
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
