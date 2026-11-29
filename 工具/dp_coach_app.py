#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dp_coach_app.py
===============
DP Coach Studio 现代化纯本地桌面客户端（CustomTkinter 柔和浅色卡片布局，支持浅色/深色切换）。
默认启动尺寸 1240x840 居中显示，适配高 DPI 屏幕，确保工作台核心输入区与底部 ComfyUI 出图/回读区一眼可见。
"""

from __future__ import annotations
import tkinter as tk

import ctypes
import json
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import flex_demand_coach as core  # noqa: E402
import outfit_extractor  # noqa: E402


CATEGORY_LABELS_ZH: Dict[str, str] = {
    "framing_and_posture": "镜头与构图范围",
    "torso_and_support": "躯干与重心支撑",
    "head_and_gaze": "头部与视线神态",
    "limbs_spatial": "手脚与肢体空间",
    "lighting_and_atmosphere": "光影与氛围",
    "global": "全局规则",
}


# ==============================================================================
# 1. 无头逻辑控制器（解耦 GUI，便于单元测试与后台线程安全调用）
# ==============================================================================

class CoachAppController:
    """封装记忆库、多角色档案、独立私密外貌词、服装预设库（隔离 _私密区）、五维度拆解与 ComfyUI 全链路执行逻辑。"""

    def __init__(
        self,
        memory_path: Path = core.DEFAULT_MEMORY_PATH,
        profiles_path: Path = core.DEFAULT_PROFILES_PATH,
        private_path: Path = core.DEFAULT_PRIVATE_APPEARANCE_PATH,
        localstorage_path: Optional[str] = None,
        outfit_path: Path = core.DEFAULT_OUTFIT_PRESETS_PATH,
        private_outfit_path: Path = core.DEFAULT_PRIVATE_OUTFITS_PATH,
    ):
        self.memory_path = Path(memory_path)
        self.profiles_path = Path(profiles_path)
        self.private_path = Path(private_path)
        self.outfit_path = Path(outfit_path)
        self.private_outfit_path = Path(private_outfit_path)
        self.localstorage_path = localstorage_path
        self.memory = core.MemoryBank(self.memory_path)
        self.private_store = core.PrivateAppearanceStore(self.private_path)
        self.outfit_store = outfit_extractor.OutfitPresetStore(
            public_path=self.outfit_path,
            private_path=self.private_outfit_path,
            auto_seed=True,
        )
        self.chars, self.outfits = core.load_merged_profiles(
            self.profiles_path,
            self.localstorage_path,
            outfit_file=self.outfit_path,
            private_outfit_file=self.private_outfit_path,
            include_private_outfits=False,
        )

    def reload_all(self, localstorage_path: Optional[str] = None, include_private_outfits: bool = False) -> None:
        if localstorage_path is not None:
            self.localstorage_path = localstorage_path
        self.memory.load()
        self.private_store.load()
        self.outfit_store.load()
        self.chars, self.outfits = core.load_merged_profiles(
            self.profiles_path,
            self.localstorage_path,
            outfit_file=self.outfit_path,
            private_outfit_file=self.private_outfit_path,
            include_private_outfits=include_private_outfits,
        )

    def get_locked_summary_lines(self) -> List[str]:
        return core.verify_locked_config_integrity()

    def get_locked_compact_summary(self) -> str:
        l1, l2, l3 = core.FIXED_LORAS
        return (
            f"底模/编码器: {core.FIXED_MODELS['unet_name']} · {core.FIXED_MODELS['clip_name']}({core.FIXED_MODELS['clip_type']}) · {core.FIXED_MODELS['vae_name']}   |   "
            f"标杆采样: {core.FIXED_SAMPLER['steps']}步 / CFG {core.FIXED_SAMPLER['cfg']} / {core.FIXED_SAMPLER['sampler_name']} / {core.FIXED_SAMPLER['scheduler']} / {core.FIXED_LATENT['width']}×{core.FIXED_LATENT['height']}\n"
            f"三 LoRA 固定串联: {l1['lora_name']}({l1['strength_model']:.2f}/{l1['strength_clip']:.2f}) → "
            f"{l2['lora_name']}({l2['strength_model']:.2f}/{l2['strength_clip']:.2f}) → "
            f"{l3['lora_name']}({l3['strength_model']:.2f}/{l3['strength_clip']:.2f})   |   "
            f"仅锁人物角色卡与外貌词 · 其余姿态/构图由 AI 自由发挥"
        )

    def get_locked_summary(self) -> str:
        lines = self.get_locked_summary_lines()
        lines.append("自由写作边界: 仅锁定人物角色卡与外貌词（含防串词）；姿态、构图、半身/特写、穿搭细节均可由 AI/用户自由发挥")
        return "\n".join(lines)

    def list_character_keys(self) -> List[str]:
        return list(self.chars.keys())

    def get_outfit_pool(self, include_private: bool = False) -> Dict[str, Dict[str, Any]]:
        pool = {k: dict(v) for k, v in core.OUTFIT_PRESETS.items()}
        for k, v in self.outfit_store.to_outfit_dict(include_private=include_private).items():
            pool[k] = dict(v)
        for k, v in self.outfits.items():
            if k not in pool and (include_private or not v.get("is_private")):
                pool[k] = dict(v)
        return pool

    def list_outfit_keys(self, include_private: bool = False) -> List[str]:
        return list(self.get_outfit_pool(include_private=include_private).keys())

    def search_outfits(self, query: str = "", include_private: bool = False) -> List[Dict[str, Any]]:
        results = self.outfit_store.search(query=query, include_private=include_private)
        seen = {r["id"] for r in results}
        builtin_hits = core.search_outfit_presets(dict(core.OUTFIT_PRESETS), query)
        if not query.strip():
            for oid, o in reversed(list(core.OUTFIT_PRESETS.items())):
                if oid not in seen:
                    results.insert(
                        0,
                        {
                            "id": oid,
                            "name": o.get("name", oid),
                            "style": "内置默认",
                            "outfit_layer": o["outfit_layer"],
                            "is_private": False,
                            "source": "builtin",
                        },
                    )
        else:
            for o in builtin_hits:
                oid = str(o.get("id", ""))
                if oid and oid not in seen:
                    results.append(
                        {
                            "id": oid,
                            "name": o.get("name", oid),
                            "style": "内置默认",
                            "outfit_layer": o["outfit_layer"],
                            "is_private": False,
                            "source": "builtin",
                        }
                    )
        return results

    def import_outfits_from_source(self, source_path: Path) -> Dict[str, Any]:
        report = self.outfit_store.import_from_source(Path(source_path))
        self.reload_all(include_private_outfits=False)
        return report

    def list_private_scopes(self) -> List[str]:
        scopes = ["*"] + [cid for cid in self.chars.keys() if cid != "*"]
        for k in self.private_store.entries.keys():
            if k not in scopes:
                scopes.append(k)
        return scopes

    def get_private_entry(self, scope_key: str) -> Dict[str, Any]:
        return self.private_store.get_entry(scope_key)

    def save_private_entry(self, scope_key: str, enabled: bool, tags: str, note: str = "") -> Dict[str, Any]:
        return self.private_store.update_entry(scope_key=scope_key, enabled=enabled, tags=tags, note=note)

    def get_effective_private_tags(self, char_id: str, use_private: bool = True) -> str:
        if not use_private:
            return ""
        return self.private_store.get_effective_tags(char_id)

    def resolve_char_and_outfit(
        self,
        char_id: str,
        outfit_id: Optional[str],
        custom_outfit: str = "",
        include_private_outfits: bool = False,
    ) -> Tuple[Dict[str, Any], str, str]:
        prof = core.resolve_character_profile(char_id, self.chars)
        pool = self.get_outfit_pool(include_private=include_private_outfits)
        oid, olayer = core.resolve_outfit_layer(prof, pool, outfit_id, custom_outfit)
        return prof, oid, olayer

    def generate_candidates(
        self,
        char_id: str,
        outfit_id: Optional[str],
        custom_outfit: str,
        demand: str,
        scraped_tags: str,
        framing_mode: str = "auto",
        count: int = 4,
        use_private: bool = True,
        include_private_outfits: bool = False,
    ) -> Dict[str, Any]:
        prof, oid, olayer = self.resolve_char_and_outfit(
            char_id, outfit_id, custom_outfit, include_private_outfits=include_private_outfits
        )
        priv_tags = self.get_effective_private_tags(prof["id"], use_private=use_private)
        return core.generate_pose_candidates(
            demand=demand,
            scraped_tags=scraped_tags,
            memory=self.memory,
            char_profile=prof,
            all_chars=self.chars,
            outfit_name=oid,
            outfit_layer=olayer,
            framing_mode=framing_mode,
            count=count,
            private_appearance_tags=priv_tags,
        )

    def audit_pose(
        self,
        char_id: str,
        outfit_id: Optional[str],
        custom_outfit: str,
        pose_layer: str,
        extra_neg: str = "",
        use_private: bool = True,
        include_private_outfits: bool = False,
    ) -> Tuple[core.AuditReport, str, str, Dict[str, Any]]:
        prof, _oid, olayer = self.resolve_char_and_outfit(
            char_id, outfit_id, custom_outfit, include_private_outfits=include_private_outfits
        )
        priv_tags = self.get_effective_private_tags(prof["id"], use_private=use_private)
        report = core.audit_pose_and_extras(
            pose_prompt=pose_layer,
            memory=self.memory,
            char_profile=prof,
            all_chars=self.chars,
            outfit_layer=olayer,
            extra_negative=extra_neg,
            private_appearance_tags=priv_tags,
        )
        full_pos, full_neg = core.assemble_full_prompt(
            identity_layer=prof["identity_layer"],
            outfit_layer=olayer,
            pose_layer=pose_layer,
            forbidden_tags=str(prof.get("forbidden_tags", "")),
            private_appearance_tags=priv_tags,
        )
        status_summary = core.build_status_summary(
            report=report,
            char_profile=prof,
            private_appearance_tags=priv_tags,
            execution_mode="audit_only",
        )
        return report, full_pos, full_neg, status_summary

    def run_generation(
        self,
        server_url: str,
        char_id: str,
        outfit_id: Optional[str],
        custom_outfit: str,
        pose_layer: str,
        output_dir: Path,
        seed: Optional[int],
        prefix: Optional[str],
        dry_run: bool = False,
        use_private: bool = True,
        include_private_outfits: bool = False,
    ) -> Dict[str, Any]:
        prof, oid, olayer = self.resolve_char_and_outfit(
            char_id, outfit_id, custom_outfit, include_private_outfits=include_private_outfits
        )
        priv_tags = self.get_effective_private_tags(prof["id"], use_private=use_private)
        return core.run_comfyui_generation(
            server_url=server_url,
            char_profile=prof,
            all_chars=self.chars,
            outfit_id=oid,
            outfit_layer=olayer,
            pose_layer=pose_layer,
            memory=self.memory,
            output_dir=output_dir,
            seed=seed,
            prefix=prefix,
            dry_run=dry_run,
            private_appearance_tags=priv_tags,
        )

    def import_memory_file(self, src_path: Path) -> Tuple[int, int]:
        return self.memory.import_from_file(src_path)

    def verify_png(self, png_path: Path) -> Dict[str, Any]:
        return core.verify_png_metadata(png_path)

    def verify_png_with_status(self, png_path: Path, char_id: str, use_private: bool = True) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        prof = core.resolve_character_profile(char_id, self.chars)
        priv_tags = self.get_effective_private_tags(prof["id"], use_private=use_private)
        info = self.verify_png(png_path)
        dummy_report = core.AuditReport(passed=True, issues=[], normalized_pose_tags=[])
        summary = core.build_status_summary(
            report=dummy_report,
            char_profile=prof,
            private_appearance_tags=priv_tags,
            execution_mode="executed",
            prompt_id=f"local-png:{Path(png_path).name}",
            verified_images=[info],
        )
        return info, summary


# ==============================================================================
# 2. 现代化 CustomTkinter 桌面客户端（1240x840 居中 · 默认柔和浅色主题）
# ==============================================================================

def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _pick_ui_font() -> str:
    if sys.platform == "win32":
        return "Microsoft YaHei UI"
    if sys.platform == "darwin":
        return "PingFang SC"
    return "Noto Sans CJK SC"


def _pick_mono_font() -> str:
    if sys.platform == "win32":
        return "Consolas"
    if sys.platform == "darwin":
        return "Menlo"
    return "DejaVu Sans Mono"


def compute_centered_geometry(screen_w: int, screen_h: int, target_w: int = 1240, target_h: int = 840) -> Tuple[int, int, int, int]:
    """计算默认 1240x840 并居中的窗口几何尺寸（小屏安全保护，不超出任务栏）。"""
    w = min(target_w, max(980, screen_w - 32))
    h = min(target_h, max(660, screen_h - 48))
    x = max(0, (screen_w - w) // 2)
    y = max(8, (screen_h - h) // 2 - 14)
    return w, h, x, y


def launch_desktop_app() -> int:
    _enable_windows_dpi_awareness()

    try:
        import customtkinter as ctk
        from tkinter import filedialog, messagebox
    except ImportError as exc:
        print(
            f"[ERROR] 缺少现代桌面端依赖 ({exc})。\n"
            "请先安装依赖:\n"
            "    pip install customtkinter pillow\n"
            "或直接运行 Windows 打包脚本: 工具\\打包.bat\n"
            "也可以直接使用纯命令行模式: python 工具/flex_demand_coach.py --help",
            file=sys.stderr,
        )
        return 1

    try:
        from PIL import Image
        has_pil = True
    except ImportError:
        Image = None  # type: ignore
        has_pil = False

    controller = CoachAppController()
    ui_font = _pick_ui_font()
    mono_font = _pick_mono_font()

    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")

    C_BG_APP = ("#FBF7FC", "#0F172A")
    C_CARD = ("#FFFFFF", "#162136")
    C_CARD_ALT = ("#F6F1FB", "#1C2942")
    C_BORDER = ("#E4D9F2", "#2C3D5C")
    C_TEXT = ("#262335", "#F1F5F9")
    C_MUTED = ("#6B6480", "#94A3B8")
    C_ACCENT = ("#7C5CFC", "#38BDF8")
    C_PRIMARY_BTN = ("#8B6CF6", "#0284C7")
    C_PRIMARY_HOVER = ("#7352EE", "#0369A1")
    C_SUCCESS_BTN = ("#16A37A", "#10B981")
    C_SUCCESS_HOVER = ("#0F8A66", "#059669")
    C_PASS_BG = ("#ECFDF5", "#0E2D24")
    C_PASS_BORDER = ("#A7F3D0", "#065F46")
    C_PASS_TEXT = ("#047857", "#6EE7B7")
    C_WARN_BG = ("#FFF8EB", "#2C1F0E")
    C_WARN_BORDER = ("#FCD34D", "#92400E")
    C_WARN_TEXT = ("#B45309", "#FDE68A")
    C_ERR_BG = ("#FFF1F2", "#34141D")
    C_ERR_BORDER = ("#FDA4AF", "#9F1239")
    C_ERR_TEXT = ("#BE123C", "#FDA4AF")
    C_PRIV_BG = ("#F3EFFF", "#1B2544")
    C_PRIV_BORDER = ("#C4B5FD", "#3B82F6")

    root = ctk.CTk()
    root.title("DP Coach Studio · 多角色动作工作台 / 私密外貌词 / ComfyUI 全链路回读")

    sw = max(1080, root.winfo_screenwidth())
    sh = max(720, root.winfo_screenheight())
    init_w, init_h, pos_x, pos_y = compute_centered_geometry(sw, sh, target_w=1240, target_h=840)
    root.geometry(f"{init_w}x{init_h}+{pos_x}+{pos_y}")
    root.minsize(1020, 680)
    root.configure(fg_color=C_BG_APP)

    bg_queue: queue.Queue[Tuple[str, Any]] = queue.Queue()

    def bind_auto_wrap(label_widget: Any, container_widget: Any = None, min_wrap: int = 220, padding: int = 34) -> None:
        """
        DPI 缩放安全的自动换行：
        将容器 event.width 除以 CTk 缩放倍率后再赋给 wraplength，彻底消除高 DPI 下右侧文本截断。
        """
        target = container_widget or label_widget

        def _on_resize(event: Any) -> None:
            try:
                scale = float(ctk.ScalingTracker.get_widget_scaling(label_widget))
            except Exception:
                scale = 1.0
            logical_w = int(event.width / max(1.0, scale))
            w = max(min_wrap, logical_w - padding)
            try:
                label_widget.configure(wraplength=w)
            except Exception:
                pass

        target.bind("<Configure>", _on_resize, add="+")

    # ------------------------------------------------------------------
    # 顶部 Header（紧凑双行锁定摘要，为下方工作台留出充足高度）
    # ------------------------------------------------------------------
    header_card = ctk.CTkFrame(root, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    header_card.pack(fill="x", padx=12, pady=(8, 4))

    header_top = ctk.CTkFrame(header_card, fg_color="transparent")
    header_top.pack(fill="x", padx=12, pady=(7, 2))

    ctk.CTkLabel(
        header_top,
        text="🌸 DP Coach Studio · 多角色工作台",
        font=(ui_font, 14, "bold"),
        text_color=C_TEXT,
    ).pack(side="left")

    ctk.CTkLabel(
        header_top,
        text=f"数据目录: {core.BASE_RUNTIME_DIR}",
        font=(mono_font, 10),
        text_color=C_MUTED,
    ).pack(side="left", padx=(12, 0))

    theme_var = ctk.StringVar(value="浅色")

    def on_theme_change(choice: str) -> None:
        ctk.set_appearance_mode("light" if choice == "浅色" else "dark")

    ctk.CTkSegmentedButton(
        header_top,
        values=["浅色", "深色"],
        variable=theme_var,
        command=on_theme_change,
        width=104,
        height=26,
        font=(ui_font, 11),
        selected_color=C_PRIMARY_BTN,
        selected_hover_color=C_PRIMARY_HOVER,
    ).pack(side="right")

    locked_lbl = ctk.CTkLabel(
        header_card,
        text=controller.get_locked_compact_summary(),
        font=(mono_font, 10),
        text_color=C_ACCENT,
        justify="left",
        anchor="w",
        wraplength=1160,
    )
    locked_lbl.pack(fill="x", padx=12, pady=(0, 7))
    bind_auto_wrap(locked_lbl, container_widget=header_card, min_wrap=560, padding=32)

    # ------------------------------------------------------------------
    # 主标签页容器
    # ------------------------------------------------------------------
    tabview = ctk.CTkTabview(
        root,
        fg_color=C_BG_APP,
        segmented_button_fg_color=C_CARD,
        segmented_button_selected_color=C_PRIMARY_BTN,
        segmented_button_selected_hover_color=C_PRIMARY_HOVER,
        segmented_button_unselected_color=C_CARD,
        text_color=C_TEXT,
        corner_radius=12,
    )
    tabview.pack(fill="both", expand=True, padx=12, pady=(0, 8))
    tabview._segmented_button.configure(font=(ui_font, 12, "bold"), height=32)

    TAB1_NAME = " 1. 工作台 · 拆解与出图 "
    TAB2_NAME = " 2. 记忆库 · 人话卡片浏览 "
    TAB3_NAME = " 3. 角色档案 & 私密外貌词 "

    tab_work = tabview.add(TAB1_NAME)
    tab_memory = tabview.add(TAB2_NAME)
    tab_chars = tabview.add(TAB3_NAME)

    def make_card(
        parent: Any,
        title: str,
        subtitle: str = "",
        border_color: Any = C_BORDER,
        fg_color: Any = C_CARD,
        pack_pady: Tuple[int, int] = (0, 8),
        pack_fill: str = "x",
    ) -> Any:
        card = ctk.CTkFrame(parent, fg_color=fg_color, border_width=1, border_color=border_color, corner_radius=12)
        card.pack(fill=pack_fill, pady=pack_pady)
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=12, pady=(8, 2))
        ctk.CTkLabel(head, text=title, font=(ui_font, 13, "bold"), text_color=C_TEXT, anchor="w").pack(side="left")
        if subtitle:
            ctk.CTkLabel(head, text=subtitle, font=(ui_font, 10), text_color=C_MUTED, anchor="e").pack(side="right")
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=12, pady=(2, 10))
        return body

    # ==================================================================
    # Tab 1: 工作台（左列：角色与需求输入；右列：上滚动预览 + 底部固定出图回读面板）
    # ==================================================================
    tab_work.grid_columnconfigure(0, weight=5, minsize=460)
    tab_work.grid_columnconfigure(1, weight=6, minsize=560)
    tab_work.grid_rowconfigure(0, weight=1)

    left_scroll = ctk.CTkScrollableFrame(tab_work, fg_color="transparent")
    left_scroll.grid(row=0, column=0, sticky="nsew", padx=(0, 6), pady=2)

    # 右列分上下：row=0 滚动预览与状态，row=1 固定在底部的 ComfyUI 出图与 PNG 回读区（永远不被挤出可视区）
    right_col = ctk.CTkFrame(tab_work, fg_color="transparent")
    right_col.grid(row=0, column=1, sticky="nsew", padx=(6, 0), pady=2)
    right_col.grid_columnconfigure(0, weight=1)
    right_col.grid_rowconfigure(0, weight=1)
    right_col.grid_rowconfigure(1, weight=0)

    right_scroll = ctk.CTkScrollableFrame(right_col, fg_color="transparent")
    right_scroll.grid(row=0, column=0, sticky="nsew", pady=(0, 6))

    # --- 左侧卡片 1: 角色、服装与私密外貌词（紧凑排布，把更多首屏高度让给需求与按钮） ---
    role_body = make_card(left_scroll, "角色 · 服装 · 私密外貌词", "仅锁角色卡与外貌词")

    var_char = ctk.StringVar(value="char-lan")
    var_outfit = ctk.StringVar(value="softgirl_sailor")
    var_outfit_search = ctk.StringVar(value="")
    var_include_priv_outfits = ctk.BooleanVar(value=False)
    var_custom_outfit = ctk.StringVar(value="")
    var_use_private = ctk.BooleanVar(value=True)
    outfit_label_to_id: Dict[str, str] = {}
    outfit_id_to_label: Dict[str, str] = {}

    def _selected_outfit_id() -> str:
        raw = var_outfit.get()
        return outfit_label_to_id.get(raw, raw)

    grid_ro = ctk.CTkFrame(role_body, fg_color="transparent")
    grid_ro.pack(fill="x", pady=(0, 5))
    grid_ro.grid_columnconfigure(1, weight=1)
    grid_ro.grid_columnconfigure(3, weight=2)

    ctk.CTkLabel(grid_ro, text="角色", font=(ui_font, 11, "bold"), text_color=C_TEXT).grid(row=0, column=0, sticky="w", padx=(0, 6), pady=3)
    opt_char = ctk.CTkOptionMenu(grid_ro, variable=var_char, values=["char-lan"], font=(ui_font, 11), height=28, fg_color=C_PRIMARY_BTN, button_color=C_PRIMARY_HOVER, dynamic_resizing=False)
    opt_char.grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=3)

    ctk.CTkLabel(grid_ro, text="服装", font=(ui_font, 11, "bold"), text_color=C_TEXT).grid(row=0, column=2, sticky="w", padx=(0, 6), pady=3)
    opt_outfit = ctk.CTkOptionMenu(grid_ro, variable=var_outfit, values=["softgirl_sailor"], font=(ui_font, 11), height=28, fg_color=C_PRIMARY_BTN, button_color=C_PRIMARY_HOVER, dynamic_resizing=False)
    opt_outfit.grid(row=0, column=3, sticky="ew", pady=3)

    ctk.CTkLabel(grid_ro, text="服装检索", font=(ui_font, 11, "bold"), text_color=C_TEXT).grid(row=1, column=0, sticky="w", padx=(0, 6), pady=3)
    ent_outfit_search = ctk.CTkEntry(
        grid_ro,
        textvariable=var_outfit_search,
        placeholder_text="关键词筛选（如 女仆 / 水手 / JK / 毛衣 / 露肩）",
        font=(ui_font, 11),
        height=28,
        fg_color=C_CARD_ALT,
        border_color=C_BORDER,
    )
    ent_outfit_search.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 8), pady=3)

    sw_priv_outfits = ctk.CTkSwitch(
        grid_ro,
        text="含 _私密区服装",
        variable=var_include_priv_outfits,
        font=(ui_font, 10),
        text_color=C_MUTED,
        progress_color=C_PRIMARY_BTN,
    )
    sw_priv_outfits.grid(row=1, column=3, sticky="e", pady=3)

    ctk.CTkLabel(grid_ro, text="自定义服装", font=(ui_font, 11, "bold"), text_color=C_TEXT).grid(row=2, column=0, sticky="w", padx=(0, 6), pady=3)
    ctk.CTkEntry(grid_ro, textvariable=var_custom_outfit, placeholder_text="留空则使用上方选定服装预设", font=(mono_font, 11), height=28, fg_color=C_CARD_ALT, border_color=C_BORDER).grid(row=2, column=1, columnspan=3, sticky="ew", pady=3)

    # 独立私密外貌词快捷区
    priv_quick_box = ctk.CTkFrame(role_body, fg_color=C_PRIV_BG, border_width=1, border_color=C_PRIV_BORDER, corner_radius=10)
    priv_quick_box.pack(fill="x", pady=(2, 5))

    priv_q_top = ctk.CTkFrame(priv_quick_box, fg_color="transparent")
    priv_q_top.pack(fill="x", padx=8, pady=(6, 2))
    sw_use_private = ctk.CTkSwitch(
        priv_q_top,
        text="启用「私密外貌词」拼入身份层",
        variable=var_use_private,
        font=(ui_font, 11, "bold"),
        text_color=C_TEXT,
        progress_color=C_PRIMARY_BTN,
    )
    sw_use_private.pack(side="left")

    btn_goto_private = ctk.CTkButton(
        priv_q_top,
        text="查看 / 编辑私密词 →",
        width=128,
        height=24,
        font=(ui_font, 11, "bold"),
        fg_color=C_PRIMARY_BTN,
        hover_color=C_PRIMARY_HOVER,
    )
    btn_goto_private.pack(side="right")

    lbl_priv_quick = ctk.CTkLabel(priv_quick_box, text="", font=(mono_font, 10), text_color=C_TEXT, justify="left", anchor="w", wraplength=420)
    lbl_priv_quick.pack(fill="x", padx=8, pady=(0, 6))
    bind_auto_wrap(lbl_priv_quick, container_widget=priv_quick_box, min_wrap=240, padding=24)

    iso_box = ctk.CTkFrame(role_body, fg_color=C_WARN_BG, border_width=1, border_color=C_WARN_BORDER, corner_radius=8)
    iso_box.pack(fill="x", pady=(0, 4))
    lbl_iso_notice = ctk.CTkLabel(
        iso_box,
        text="🔒 本工具仅锁定人物角色卡与外貌词（含防串词）及标杆 832×1216；其余姿态、构图与穿搭由 AI 自由发挥。",
        font=(ui_font, 10),
        text_color=C_WARN_TEXT,
        justify="left",
        anchor="w",
        wraplength=420,
    )
    lbl_iso_notice.pack(fill="x", padx=8, pady=5)
    bind_auto_wrap(lbl_iso_notice, container_widget=iso_box, min_wrap=240, padding=24)

    lbl_char_info = ctk.CTkLabel(role_body, text="", font=(mono_font, 10), text_color=C_MUTED, justify="left", anchor="w", wraplength=420)
    lbl_char_info.pack(fill="x", pady=(2, 0))
    bind_auto_wrap(lbl_char_info, container_widget=role_body, min_wrap=240, padding=24)

    # --- 左侧卡片 2: 需求拆解与姿态编辑（增加自然语言需求框高度，按钮首屏清晰可见） ---
    demand_body = make_card(left_scroll, "需求拆解与姿态编辑", "姿态/构图/半身/坐姿腿部可自由书写")

    ctk.CTkLabel(demand_body, text="自然语言动作 / 场景需求", font=(ui_font, 12, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", pady=(0, 3))
    txt_demand = ctk.CTkTextbox(demand_body, height=130, wrap="word", font=(ui_font, 12), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_demand.pack(fill="x", pady=(0, 6))
    txt_demand.insert(
        "1.0",
        "模仿草神坐姿：双腿向前张开、双膝抬起、脚在前方内侧靠拢、上半身微后靠、单手在身后床面撑住重心、头部微偏",
    )

    ctk.CTkLabel(
        demand_body,
        text="参考 Tag（逗号分隔；仅拦截跨角色串词，其余自由保留）",
        font=(ui_font, 11, "bold"),
        text_color=C_TEXT,
        anchor="w",
    ).pack(fill="x", pady=(0, 3))
    txt_scraped = ctk.CTkTextbox(demand_body, height=52, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_scraped.pack(fill="x", pady=(0, 6))
    txt_scraped.insert("1.0", "sitting on bed, spread legs")

    row_opts = ctk.CTkFrame(demand_body, fg_color="transparent")
    row_opts.pack(fill="x", pady=(0, 6))
    var_framing = ctk.StringVar(value="auto")
    var_count = ctk.StringVar(value="4")

    ctk.CTkLabel(row_opts, text="构图偏好", font=(ui_font, 11), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkOptionMenu(
        row_opts,
        variable=var_framing,
        values=["auto", "sitting", "waist", "closeup"],
        width=98,
        height=26,
        font=(mono_font, 11),
        fg_color=C_PRIMARY_BTN,
        button_color=C_PRIMARY_HOVER,
    ).pack(side="left", padx=(0, 12))

    ctk.CTkLabel(row_opts, text="候选组数", font=(ui_font, 11), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkSegmentedButton(
        row_opts,
        values=["1", "2", "3", "4"],
        variable=var_count,
        width=120,
        height=26,
        font=(mono_font, 11),
        selected_color=C_PRIMARY_BTN,
        selected_hover_color=C_PRIMARY_HOVER,
    ).pack(side="left")

    row_action_btns = ctk.CTkFrame(demand_body, fg_color="transparent")
    row_action_btns.pack(fill="x", pady=(2, 0))
    row_action_btns.grid_columnconfigure(0, weight=1)
    row_action_btns.grid_columnconfigure(1, weight=1)

    btn_coach = ctk.CTkButton(
        row_action_btns,
        text="✨ 五维度生成差异化候选",
        height=38,
        font=(ui_font, 12, "bold"),
        fg_color=C_PRIMARY_BTN,
        hover_color=C_PRIMARY_HOVER,
    )
    btn_coach.grid(row=0, column=0, sticky="ew", padx=(0, 5))

    btn_audit = ctk.CTkButton(
        row_action_btns,
        text="🛡️ 核对当前姿态层对错",
        height=38,
        font=(ui_font, 12, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_audit.grid(row=0, column=1, sticky="ew", padx=(5, 0))

    # --- 左侧卡片 3: 命中好动作与参考笔记 ---
    notes_body = make_card(left_scroll, "命中的历史好动作与参考笔记", "非强制参考 · 辅助防僵硬")
    txt_coach_notes = ctk.CTkTextbox(notes_body, height=130, wrap="word", font=(ui_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_coach_notes.pack(fill="both", expand=True)
    txt_coach_notes.insert("1.0", "点击“五维度生成差异化候选”后，这里将展示命中的好动作片段与温和参考提醒。")
    txt_coach_notes.configure(state="disabled")

    # --- 右侧上部滚动区卡片 1: 动作候选与四层提示词组装 ---
    cand_body = make_card(right_scroll, "动作候选与四层提示词组装", "姿态层可自由编辑")

    cand_state: Dict[str, Any] = {"result": None, "current_idx": 0}
    cand_seg_var = ctk.StringVar(value="候选 1")
    cand_label_map: Dict[str, int] = {"候选 1": 0, "候选 2": 1, "候选 3": 2, "候选 4": 3}

    def on_cand_seg_click(val: str) -> None:
        show_candidate(cand_label_map.get(val, 0))

    seg_cands = ctk.CTkSegmentedButton(
        cand_body,
        values=["候选 1", "候选 2", "候选 3", "候选 4"],
        variable=cand_seg_var,
        command=on_cand_seg_click,
        font=(ui_font, 11, "bold"),
        height=30,
        selected_color=C_PRIMARY_BTN,
        selected_hover_color=C_PRIMARY_HOVER,
    )
    seg_cands.pack(fill="x", pady=(0, 6))

    rationale_box = ctk.CTkFrame(cand_body, fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, corner_radius=8)
    rationale_box.pack(fill="x", pady=(0, 6))
    lbl_cand_rationale = ctk.CTkLabel(
        rationale_box,
        text="点击左侧“五维度生成差异化候选”即可生成多组自然动作方案。",
        font=(ui_font, 11, "bold"),
        text_color=C_ACCENT,
        justify="left",
        anchor="w",
        wraplength=540,
    )
    lbl_cand_rationale.pack(fill="x", padx=8, pady=6)
    bind_auto_wrap(lbl_cand_rationale, container_widget=rationale_box, min_wrap=300, padding=24)

    # 双列紧凑展示：左=姿态与情绪层编辑，右=五维度拆解详情
    cand_split = ctk.CTkFrame(cand_body, fg_color="transparent")
    cand_split.pack(fill="x", pady=(0, 6))
    cand_split.grid_columnconfigure(0, weight=1)
    cand_split.grid_columnconfigure(1, weight=1)

    pose_head = ctk.CTkFrame(cand_split, fg_color="transparent")
    pose_head.grid(row=0, column=0, sticky="ew", padx=(0, 5), pady=(0, 3))
    ctk.CTkLabel(pose_head, text="姿态与情绪层（可自由编辑）", font=(ui_font, 11, "bold"), text_color=C_TEXT).pack(side="left")
    btn_sync_preview = ctk.CTkButton(
        pose_head,
        text="同步预览",
        width=74,
        height=22,
        font=(ui_font, 10),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_sync_preview.pack(side="right")

    ctk.CTkLabel(cand_split, text="五维度拆解详情", font=(ui_font, 11, "bold"), text_color=C_TEXT, anchor="w").grid(row=0, column=1, sticky="w", padx=(5, 0), pady=(0, 3))

    txt_pose_edit = ctk.CTkTextbox(cand_split, height=92, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_pose_edit.grid(row=1, column=0, sticky="nsew", padx=(0, 5))

    txt_dims = ctk.CTkTextbox(cand_split, height=92, wrap="word", font=(mono_font, 10), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_dims.grid(row=1, column=1, sticky="nsew", padx=(5, 0))

    ctk.CTkLabel(
        cand_body,
        text="完整四层正向（含启用的私密外貌词） + 负向（含角色专属防串负向）只读预览",
        font=(ui_font, 11, "bold"),
        text_color=C_TEXT,
        anchor="w",
    ).pack(fill="x", pady=(0, 3))
    txt_full_preview = ctk.CTkTextbox(cand_body, height=112, wrap="word", font=(mono_font, 10), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_full_preview.pack(fill="x")

    # --- 右侧上部滚动区卡片 2: 清晰状态核对区（一眼看清对错） ---
    status_body = make_card(right_scroll, "状态核对清单 · 一眼看清对错", "已通过项 / 拦截与修正 / 出图校验")

    status_cols = ctk.CTkFrame(status_body, fg_color="transparent")
    status_cols.pack(fill="x")
    status_cols.grid_columnconfigure(0, weight=1)
    status_cols.grid_columnconfigure(1, weight=1)

    pass_box = ctk.CTkFrame(status_cols, fg_color=C_PASS_BG, border_width=1, border_color=C_PASS_BORDER, corner_radius=10)
    pass_box.grid(row=0, column=0, sticky="nsew", padx=(0, 5), pady=(0, 6))
    ctk.CTkLabel(pass_box, text="✅ 已通过项", font=(ui_font, 11, "bold"), text_color=C_PASS_TEXT, anchor="w").pack(fill="x", padx=8, pady=(6, 2))
    lbl_status_pass = ctk.CTkLabel(pass_box, text="等待生成或核对...", font=(ui_font, 10), text_color=C_PASS_TEXT, justify="left", anchor="w", wraplength=240)
    lbl_status_pass.pack(fill="x", padx=8, pady=(0, 6))
    bind_auto_wrap(lbl_status_pass, container_widget=pass_box, min_wrap=160, padding=20)

    catch_box = ctk.CTkFrame(status_cols, fg_color=C_WARN_BG, border_width=1, border_color=C_WARN_BORDER, corner_radius=10)
    catch_box.grid(row=0, column=1, sticky="nsew", padx=(5, 0), pady=(0, 6))
    lbl_catch_title = ctk.CTkLabel(catch_box, text="⚠️ 已拦截 / 修正 / 参考项", font=(ui_font, 11, "bold"), text_color=C_WARN_TEXT, anchor="w")
    lbl_catch_title.pack(fill="x", padx=8, pady=(6, 2))
    lbl_status_catch = ctk.CTkLabel(catch_box, text="暂无拦截或参考提示。", font=(ui_font, 10), text_color=C_WARN_TEXT, justify="left", anchor="w", wraplength=240)
    lbl_status_catch.pack(fill="x", padx=8, pady=(0, 6))
    bind_auto_wrap(lbl_status_catch, container_widget=catch_box, min_wrap=160, padding=20)

    exec_status_box = ctk.CTkFrame(status_body, fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, corner_radius=10)
    exec_status_box.pack(fill="x")
    ctk.CTkLabel(exec_status_box, text="🖼️ 最终出图与 PNG 元数据校验状态", font=(ui_font, 11, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", padx=8, pady=(6, 2))
    lbl_status_exec = ctk.CTkLabel(exec_status_box, text="• [待出图] 尚未提交 ComfyUI 任务。", font=(ui_font, 10), text_color=C_MUTED, justify="left", anchor="w", wraplength=520)
    lbl_status_exec.pack(fill="x", padx=8, pady=(0, 6))
    bind_auto_wrap(lbl_status_exec, container_widget=exec_status_box, min_wrap=300, padding=20)

    def render_status_summary(summary: Dict[str, Any]) -> None:
        passed_lines = [f"• {item}" for item in summary.get("passed_items", [])]
        lbl_status_pass.configure(text="\n".join(passed_lines) if passed_lines else "• 无")

        caught = summary.get("caught_or_adjusted_items", [])
        has_block = any(c.get("level") == "拦截" for c in caught)
        if has_block:
            catch_box.configure(fg_color=C_ERR_BG, border_color=C_ERR_BORDER)
            lbl_catch_title.configure(text="❌ 存在拦截项（需处理后才能出图）", text_color=C_ERR_TEXT)
            lbl_status_catch.configure(text_color=C_ERR_TEXT)
        else:
            catch_box.configure(fg_color=C_WARN_BG, border_color=C_WARN_BORDER)
            lbl_catch_title.configure(text="💡 已修正 / 柔性参考项（不阻断出图）", text_color=C_WARN_TEXT)
            lbl_status_catch.configure(text_color=C_WARN_TEXT)

        if caught:
            c_lines = [f"• [{c['level']}] {c['title']}: {c['detail']}" for c in caught]
            lbl_status_catch.configure(text="\n".join(c_lines))
        else:
            lbl_status_catch.configure(text="• 无拦截、无冲突，全部干净通过。")

        ex_items = summary.get("execution_status_items", [])
        ex_lines = [f"• [{e['status']}] {e['label']} — {e['detail']}" for e in ex_items]
        has_fail = any(e.get("status") == "FAIL" for e in ex_items)
        all_pass = bool(ex_items) and all(e.get("status") == "PASS" for e in ex_items)
        if has_fail:
            exec_status_box.configure(fg_color=C_ERR_BG, border_color=C_ERR_BORDER)
            lbl_status_exec.configure(text_color=C_ERR_TEXT)
        elif all_pass:
            exec_status_box.configure(fg_color=C_PASS_BG, border_color=C_PASS_BORDER)
            lbl_status_exec.configure(text_color=C_PASS_TEXT)
        else:
            exec_status_box.configure(fg_color=C_CARD_ALT, border_color=C_BORDER)
            lbl_status_exec.configure(text_color=C_MUTED)
        lbl_status_exec.configure(text="\n".join(ex_lines) if ex_lines else "• [待出图]")

    # --- 右侧底部固定区: ComfyUI 全链路出图 & PNG Chunk 双字段回读验证（初始打开即清晰易点！） ---
    exec_dock = ctk.CTkFrame(right_col, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    exec_dock.grid(row=1, column=0, sticky="ew")

    exec_head = ctk.CTkFrame(exec_dock, fg_color="transparent")
    exec_head.pack(fill="x", padx=12, pady=(8, 2))
    ctk.CTkLabel(exec_head, text="ComfyUI 全链路出图 & PNG Chunk 双字段回读验证", font=(ui_font, 13, "bold"), text_color=C_TEXT).pack(side="left")
    ctk.CTkLabel(exec_head, text="三 LoRA 串联 + Workflow 嵌入", font=(ui_font, 10), text_color=C_MUTED).pack(side="right")

    exec_body = ctk.CTkFrame(exec_dock, fg_color="transparent")
    exec_body.pack(fill="x", padx=12, pady=(2, 10))

    var_server = ctk.StringVar(value="http://127.0.0.1:8188")
    var_seed = ctk.StringVar(value="")
    var_outdir = ctk.StringVar(value=str(core.DEFAULT_OUTPUT_DIR))
    var_prefix = ctk.StringVar(value="")

    grid_ex = ctk.CTkFrame(exec_body, fg_color="transparent")
    grid_ex.pack(fill="x", pady=(0, 4))
    grid_ex.grid_columnconfigure(1, weight=2)
    grid_ex.grid_columnconfigure(3, weight=1)
    grid_ex.grid_columnconfigure(5, weight=1)

    ctk.CTkLabel(grid_ex, text="地址", font=(ui_font, 11), text_color=C_TEXT).grid(row=0, column=0, sticky="w", padx=(0, 4), pady=2)
    ctk.CTkEntry(grid_ex, textvariable=var_server, height=26, font=(mono_font, 10), fg_color=C_CARD_ALT, border_color=C_BORDER).grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=2)

    ctk.CTkLabel(grid_ex, text="Seed", font=(ui_font, 11), text_color=C_TEXT).grid(row=0, column=2, sticky="w", padx=(0, 4), pady=2)
    ctk.CTkEntry(grid_ex, textvariable=var_seed, placeholder_text="空=随机", height=26, font=(mono_font, 10), fg_color=C_CARD_ALT, border_color=C_BORDER).grid(row=0, column=3, sticky="ew", padx=(0, 8), pady=2)

    ctk.CTkLabel(grid_ex, text="前缀", font=(ui_font, 11), text_color=C_TEXT).grid(row=0, column=4, sticky="w", padx=(0, 4), pady=2)
    ctk.CTkEntry(grid_ex, textvariable=var_prefix, placeholder_text="可选", height=26, font=(mono_font, 10), fg_color=C_CARD_ALT, border_color=C_BORDER).grid(row=0, column=5, sticky="ew", pady=2)

    row_dir = ctk.CTkFrame(exec_body, fg_color="transparent")
    row_dir.pack(fill="x", pady=(0, 6))
    ctk.CTkLabel(row_dir, text="输出目录", font=(ui_font, 11), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkEntry(row_dir, textvariable=var_outdir, height=26, font=(mono_font, 10), fg_color=C_CARD_ALT, border_color=C_BORDER).pack(side="left", fill="x", expand=True, padx=(0, 6))

    def browse_outdir() -> None:
        chosen = filedialog.askdirectory(initialdir=var_outdir.get() or str(core.BASE_RUNTIME_DIR))
        if chosen:
            var_outdir.set(chosen)

    ctk.CTkButton(
        row_dir,
        text="浏览...",
        width=68,
        height=26,
        font=(ui_font, 11),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
        command=browse_outdir,
    ).pack(side="left")

    row_ex_btns = ctk.CTkFrame(exec_body, fg_color="transparent")
    row_ex_btns.pack(fill="x", pady=(0, 6))
    row_ex_btns.grid_columnconfigure(0, weight=2)
    row_ex_btns.grid_columnconfigure(1, weight=1)
    row_ex_btns.grid_columnconfigure(2, weight=1)

    btn_generate = ctk.CTkButton(
        row_ex_btns,
        text="🚀 执行全链路出图 + PNG 回读校验",
        height=36,
        font=(ui_font, 12, "bold"),
        fg_color=C_SUCCESS_BTN,
        hover_color=C_SUCCESS_HOVER,
    )
    btn_generate.grid(row=0, column=0, sticky="ew", padx=(0, 6))

    btn_dryrun = ctk.CTkButton(
        row_ex_btns,
        text="📄 Dry-Run 预检",
        height=36,
        font=(ui_font, 11, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_dryrun.grid(row=0, column=1, sticky="ew", padx=(0, 6))

    btn_verify_png = ctk.CTkButton(
        row_ex_btns,
        text="🔍 回读校验本地 PNG",
        height=36,
        font=(ui_font, 11, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_verify_png.grid(row=0, column=2, sticky="ew")

    exec_bottom = ctk.CTkFrame(exec_body, fg_color="transparent")
    exec_bottom.pack(fill="x")
    exec_bottom.grid_columnconfigure(0, weight=3)
    exec_bottom.grid_columnconfigure(1, weight=0)

    txt_exec_log = ctk.CTkTextbox(exec_bottom, height=132, wrap="word", font=(mono_font, 10), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_exec_log.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

    preview_card = ctk.CTkFrame(exec_bottom, fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, corner_radius=10, width=138, height=132)
    preview_card.grid(row=0, column=1, sticky="ns")
    preview_card.grid_propagate(False)

    lbl_img_preview = ctk.CTkLabel(
        preview_card,
        text="出图预览区\n(832×1216\n验证后显示)",
        font=(ui_font, 10),
        text_color=C_MUTED,
        justify="center",
    )
    lbl_img_preview.pack(fill="both", expand=True, padx=4, pady=(4, 2))

    preview_holder: Dict[str, Any] = {"ctk_img": None, "last_path": None}

    def open_full_preview() -> None:
        p = preview_holder.get("last_path")
        if not p or not Path(p).exists() or not has_pil:
            return
        top = ctk.CTkToplevel(root)
        top.title(f"原图预览 · {Path(p).name}")
        top.geometry("600x820")
        im = Image.open(p)
        ratio = min(560 / max(1, im.width), 760 / max(1, im.height))
        nw, nh = max(1, int(im.width * ratio)), max(1, int(im.height * ratio))
        big_img = ctk.CTkImage(light_image=im, dark_image=im, size=(nw, nh))
        lbl = ctk.CTkLabel(top, image=big_img, text="")
        lbl.image = big_img  # type: ignore
        lbl.pack(fill="both", expand=True, padx=16, pady=16)

    btn_zoom_img = ctk.CTkButton(
        preview_card,
        text="放大查看",
        height=22,
        font=(ui_font, 10),
        fg_color=C_CARD,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
        command=open_full_preview,
        state="disabled",
    )
    btn_zoom_img.pack(fill="x", padx=6, pady=(0, 5))

    def show_png_thumbnail(png_path_str: str) -> None:
        preview_holder["last_path"] = png_path_str
        if not has_pil:
            lbl_img_preview.configure(image=None, text=f"已验证:\n{Path(png_path_str).name}")
            return
        try:
            im = Image.open(png_path_str)
            max_w, max_h = 122, 96
            ratio = min(max_w / max(1, im.width), max_h / max(1, im.height))
            nw, nh = max(1, int(im.width * ratio)), max(1, int(im.height * ratio))
            cimg = ctk.CTkImage(light_image=im, dark_image=im, size=(nw, nh))
            preview_holder["ctk_img"] = cimg
            lbl_img_preview.configure(image=cimg, text="")
            btn_zoom_img.configure(state="normal")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Tab 1 逻辑绑定
    # ------------------------------------------------------------------
    def update_full_preview_box(full_pos: str, full_neg: str) -> None:
        txt_full_preview.configure(state="normal")
        txt_full_preview.delete("1.0", "end")
        txt_full_preview.insert(
            "1.0",
            f"[正向 4 层（不含任何内置体型段）]\n{full_pos}\n\n"
            f"[负向（固定底层防畸形 + 当前角色专属 forbiddenTags）]\n{full_neg}\n",
        )
        txt_full_preview.configure(state="disabled")

    def refresh_private_quick_banner() -> None:
        cid = var_char.get()
        eff = controller.get_effective_private_tags(cid, use_private=True)
        enabled_now = bool(var_use_private.get())
        if not eff:
            msg = f"当前角色 ({cid}) 暂无启用的私密外貌词。点击右侧按钮可查看或添加。"
        elif not enabled_now:
            msg = f"已配置私密外貌词（当前开关已关闭，本轮不拼入）: {eff}"
        else:
            msg = f"本轮生效的私密外貌词（全局 * + {cid}）: {eff}"
        lbl_priv_quick.configure(text=msg)

    def sync_prompt_preview_from_pose() -> None:
        pose_now = txt_pose_edit.get("1.0", "end").strip()
        if not pose_now:
            return
        try:
            _rep, fpos, fneg, summary = controller.audit_pose(
                var_char.get(),
                _selected_outfit_id(),
                var_custom_outfit.get(),
                pose_now,
                use_private=bool(var_use_private.get()),
                include_private_outfits=bool(var_include_priv_outfits.get()),
            )
            update_full_preview_box(fpos, fneg)
            render_status_summary(summary)
        except Exception:
            pass

    def refresh_char_and_outfit_info() -> None:
        cid = var_char.get()
        if cid not in controller.chars:
            return
        prof = controller.chars[cid]
        oid = _selected_outfit_id()
        pool = controller.get_outfit_pool(include_private=bool(var_include_priv_outfits.get()))
        oinfo = pool.get(oid, {})
        outfit_line = f"当前服装: {oinfo.get('name', oid)} ({oid})"
        if oinfo.get("is_private"):
            outfit_line += " [_私密区隔离]"
        if oinfo.get("outfit_layer"):
            outfit_line += f"\n服装词: {oinfo.get('outfit_layer', '')}"
        src = prof.get("source", "builtin")
        lbl_char_info.configure(
            text=(
                f"角色: {prof.get('name')} ({cid}) | 来源: {src}\n"
                f"公开外貌层: {prof.get('identity_layer', '')}\n"
                f"专属防串负向: {prof.get('forbidden_tags', '')}\n"
                f"{outfit_line}"
            )
        )

    def on_character_changed(*_args: Any) -> None:
        cid = var_char.get()
        if cid not in controller.chars:
            return
        prof = controller.chars[cid]
        def_oid = str(prof.get("default_outfit", ""))
        if def_oid in outfit_id_to_label and not var_custom_outfit.get().strip() and not var_outfit_search.get().strip():
            var_outfit.set(outfit_id_to_label[def_oid])
        refresh_char_and_outfit_info()
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()

    def on_private_switch_toggle() -> None:
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()

    sw_use_private.configure(command=on_private_switch_toggle)
    btn_sync_preview.configure(command=sync_prompt_preview_from_pose)

    def filter_outfit_dropdown(select_first: bool = False) -> None:
        q = var_outfit_search.get().strip()
        inc_priv = bool(var_include_priv_outfits.get())
        hits = controller.search_outfits(query=q, include_private=inc_priv)
        prev_id = _selected_outfit_id()
        outfit_label_to_id.clear()
        outfit_id_to_label.clear()
        labels: List[str] = []
        for item in hits:
            oid = str(item["id"])
            zh = str(item.get("name", oid)).strip()
            priv_tag = "[私] " if item.get("is_private") else ""
            short_zh = zh if len(zh) <= 18 else zh[:17] + "…"
            lbl = f"{priv_tag}{short_zh} ({oid})"
            outfit_label_to_id[lbl] = oid
            outfit_id_to_label[oid] = lbl
            labels.append(lbl)
        if not labels:
            labels = ["(无匹配服装，请更换关键词)"]
        opt_outfit.configure(values=labels)
        if not select_first and prev_id in outfit_id_to_label:
            var_outfit.set(outfit_id_to_label[prev_id])
        elif labels and labels[0] in outfit_label_to_id:
            var_outfit.set(labels[0])
        refresh_char_and_outfit_info()
        sync_prompt_preview_from_pose()

    def refresh_char_dropdowns() -> None:
        char_keys = controller.list_character_keys()
        opt_char.configure(values=char_keys)
        if var_char.get() not in char_keys and char_keys:
            var_char.set(char_keys[0])
        filter_outfit_dropdown(select_first=False)
        on_character_changed()

    opt_char.configure(command=lambda _v: on_character_changed())
    opt_outfit.configure(command=lambda _v: (refresh_char_and_outfit_info(), sync_prompt_preview_from_pose()))
    sw_priv_outfits.configure(command=lambda: filter_outfit_dropdown(select_first=False))
    ent_outfit_search.bind("<KeyRelease>", lambda _e: filter_outfit_dropdown(select_first=True))

    def show_candidate(idx: int) -> None:
        res = cand_state.get("result")
        if not res or not res.get("candidates"):
            return
        cands = res["candidates"]
        if idx < 0 or idx >= len(cands):
            idx = 0
        cand_state["current_idx"] = idx
        c = cands[idx]
        status_txt = "通过" if c["audit_passed"] else "需修正"
        lbl_cand_rationale.configure(text=f"【候选 {c['index']}: {c['title']} ({status_txt})】 {c['rationale']}")

        txt_dims.configure(state="normal")
        txt_dims.delete("1.0", "end")
        for dim_name, tags in c["dimensions"].items():
            txt_dims.insert("end", f"{dim_name}: {', '.join(tags)}\n")
        txt_dims.configure(state="disabled")

        txt_pose_edit.delete("1.0", "end")
        txt_pose_edit.insert("1.0", c["pose_layer"])
        update_full_preview_box(c["positive_prompt"], c["negative_prompt"])
        if c.get("status_summary"):
            render_status_summary(c["status_summary"])

    def on_coach_click() -> None:
        demand = txt_demand.get("1.0", "end").strip()
        if not demand:
            messagebox.showwarning("提示", "请先输入自然语言动作/场景需求。")
            return
        try:
            res = controller.generate_candidates(
                char_id=var_char.get(),
                outfit_id=_selected_outfit_id(),
                custom_outfit=var_custom_outfit.get(),
                demand=demand,
                scraped_tags=txt_scraped.get("1.0", "end").strip(),
                framing_mode=var_framing.get(),
                count=int(var_count.get()),
                use_private=bool(var_use_private.get()),
                include_private_outfits=bool(var_include_priv_outfits.get()),
            )
        except Exception as exc:
            messagebox.showerror("拆解失败", str(exc))
            return

        cand_state["result"] = res
        txt_coach_notes.configure(state="normal")
        txt_coach_notes.delete("1.0", "end")
        if res["sanitize_notes"]:
            txt_coach_notes.insert("end", "[标签整理与参考提醒]\n")
            for n in res["sanitize_notes"]:
                txt_coach_notes.insert("end", f"• {n}\n")
            txt_coach_notes.insert("end", "\n")
        if res["matched_good_poses"]:
            txt_coach_notes.insert("end", "[命中的历史好动作片段]\n")
            for g in res["matched_good_poses"]:
                txt_coach_notes.insert(
                    "end",
                    f"• ({g['id']} | 角色:{g['character']}) {', '.join(g['tags'])}\n  说明: {g['note']}\n",
                )
        if not res["sanitize_notes"] and not res["matched_good_poses"]:
            txt_coach_notes.insert("end", "无额外提示。")
        txt_coach_notes.configure(state="disabled")

        labels: List[str] = []
        cand_label_map.clear()
        for i, c in enumerate(res["candidates"]):
            tag_status = "✓" if c["audit_passed"] else "!"
            lbl = f"候选 {i + 1} {tag_status} {c['title']}"
            labels.append(lbl)
            cand_label_map[lbl] = i
        seg_cands.configure(values=labels)
        cand_seg_var.set(labels[0])
        show_candidate(0)

    def on_audit_click() -> None:
        pose_text = txt_pose_edit.get("1.0", "end").strip()
        if not pose_text:
            messagebox.showwarning("提示", "姿态与情绪层为空，请先生成候选或直接输入姿态词。")
            return
        try:
            report, full_pos, full_neg, summary = controller.audit_pose(
                var_char.get(),
                _selected_outfit_id(),
                var_custom_outfit.get(),
                pose_text,
                use_private=bool(var_use_private.get()),
                include_private_outfits=bool(var_include_priv_outfits.get()),
            )
        except Exception as exc:
            messagebox.showerror("核对异常", str(exc))
            return
        update_full_preview_box(full_pos, full_neg)
        render_status_summary(summary)
        txt_exec_log.insert("end", report.format_text() + "\n\n")
        txt_exec_log.see("end")
        if not report.passed:
            messagebox.showerror("发现拦截项", report.format_text())
        else:
            messagebox.showinfo("核对通过", report.format_text())

    btn_coach.configure(command=on_coach_click)
    btn_audit.configure(command=on_audit_click)

    def append_exec_log(msg: str) -> None:
        txt_exec_log.insert("end", msg + "\n")
        txt_exec_log.see("end")

    def parse_seed() -> Optional[int]:
        raw = var_seed.get().strip()
        if not raw:
            return None
        return int(raw)

    def on_dryrun_click() -> None:
        pose_text = txt_pose_edit.get("1.0", "end").strip()
        if not pose_text:
            on_coach_click()
            pose_text = txt_pose_edit.get("1.0", "end").strip()
        if not pose_text:
            return
        try:
            seed_val = parse_seed()
            res = controller.run_generation(
                server_url=var_server.get().strip(),
                char_id=var_char.get(),
                outfit_id=_selected_outfit_id(),
                custom_outfit=var_custom_outfit.get(),
                pose_layer=pose_text,
                output_dir=Path(var_outdir.get()),
                seed=seed_val,
                prefix=var_prefix.get().strip() or None,
                dry_run=True,
                use_private=bool(var_use_private.get()),
                include_private_outfits=bool(var_include_priv_outfits.get()),
            )
        except Exception as exc:
            messagebox.showerror("Dry-Run 失败", str(exc))
            return
        if res.get("status_summary"):
            render_status_summary(res["status_summary"])
        append_exec_log(f"[Dry-Run 校验 PASS] 角色={res['character']['name']} Seed={res['seed']}")
        append_exec_log(json.dumps(res["submission_payload"], ensure_ascii=False, indent=2)[:2000] + "\n...(完整 API + Workflow 已通过核对)")

    def on_generate_click() -> None:
        pose_text = txt_pose_edit.get("1.0", "end").strip()
        if not pose_text:
            on_coach_click()
            pose_text = txt_pose_edit.get("1.0", "end").strip()
        if not pose_text:
            return
        try:
            seed_val = parse_seed()
        except ValueError:
            messagebox.showerror("参数错误", "Seed 必须是整数或留空。")
            return

        btn_generate.configure(state="disabled")
        append_exec_log("▶ 开始提交 ComfyUI 全链路任务（三 LoRA 串接 + workflow 嵌入）...")

        params = {
            "server_url": var_server.get().strip(),
            "char_id": var_char.get(),
            "outfit_id": _selected_outfit_id(),
            "custom_outfit": var_custom_outfit.get(),
            "pose_layer": pose_text,
            "output_dir": Path(var_outdir.get()),
            "seed": seed_val,
            "prefix": var_prefix.get().strip() or None,
            "use_private": bool(var_use_private.get()),
            "include_private_outfits": bool(var_include_priv_outfits.get()),
        }

        def worker() -> None:
            try:
                res = controller.run_generation(**params, dry_run=False)
                bg_queue.put(("gen_ok", res))
            except Exception as exc:
                bg_queue.put(("gen_err", f"{exc}\n{traceback.format_exc(limit=2)}"))

        threading.Thread(target=worker, daemon=True).start()

    def on_verify_png_click() -> None:
        fpath = filedialog.askopenfilename(
            title="选择要回读校验的 PNG 文件",
            initialdir=var_outdir.get() or str(core.BASE_RUNTIME_DIR),
            filetypes=[("PNG 图片", "*.png"), ("所有文件", "*.*")],
        )
        if not fpath:
            return
        try:
            info, summary = controller.verify_png_with_status(
                Path(fpath),
                char_id=var_char.get(),
                use_private=bool(var_use_private.get()),
            )
        except Exception as exc:
            append_exec_log(f"[PNG 回读 FAIL] {fpath}: {exc}")
            messagebox.showerror("PNG 元数据校验失败", str(exc))
            return
        render_status_summary(summary)
        append_exec_log(f"[PNG 回读 PASS] {json.dumps(info, ensure_ascii=False)}")
        show_png_thumbnail(fpath)
        messagebox.showinfo("PNG 回读校验通过", f"文件: {Path(fpath).name}\n已确认同时包含 prompt 与 workflow 字段且与固定配置一致。")

    btn_dryrun.configure(command=on_dryrun_click)
    btn_generate.configure(command=on_generate_click)
    btn_verify_png.configure(command=on_verify_png_click)

    # ==================================================================
    # Tab 2: 记忆库（默认人话字段卡片展示，原始 JSON 折叠按需查看）
    # ==================================================================
    tab_memory.grid_columnconfigure(0, weight=1)
    tab_memory.grid_rowconfigure(1, weight=1)

    mem_filter_card = ctk.CTkFrame(tab_memory, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    mem_filter_card.grid(row=0, column=0, sticky="ew", pady=(4, 6))

    mem_top = ctk.CTkFrame(mem_filter_card, fg_color="transparent")
    mem_top.pack(fill="x", padx=12, pady=8)

    var_mem_kind = ctk.StringVar(value="all")
    var_mem_char = ctk.StringVar(value="")
    var_mem_query = ctk.StringVar(value="")

    ctk.CTkLabel(mem_top, text="类型", font=(ui_font, 11, "bold"), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkOptionMenu(
        mem_top,
        variable=var_mem_kind,
        values=["all", "mistake", "good_pose"],
        width=112,
        height=28,
        font=(mono_font, 11),
        fg_color=C_PRIMARY_BTN,
        button_color=C_PRIMARY_HOVER,
    ).pack(side="left", padx=(0, 10))

    ctk.CTkLabel(mem_top, text="角色过滤(空=全部)", font=(ui_font, 11), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkEntry(mem_top, textvariable=var_mem_char, width=116, height=28, placeholder_text="* 或 char-lan", font=(mono_font, 11), fg_color=C_CARD_ALT, border_color=C_BORDER).pack(side="left", padx=(0, 10))

    ctk.CTkLabel(mem_top, text="关键词", font=(ui_font, 11), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkEntry(mem_top, textvariable=var_mem_query, width=170, height=28, placeholder_text="输入关键词搜索", font=(ui_font, 11), fg_color=C_CARD_ALT, border_color=C_BORDER).pack(side="left", padx=(0, 8))

    btn_mem_refresh = ctk.CTkButton(mem_top, text="🔄 检索 / 刷新", width=104, height=28, font=(ui_font, 11, "bold"), fg_color=C_PRIMARY_BTN, hover_color=C_PRIMARY_HOVER)
    btn_mem_refresh.pack(side="left", padx=(0, 8))
    btn_mem_import = ctk.CTkButton(mem_top, text="📥 导入旧记忆文件 (.jsonl / .json)", width=200, height=28, font=(ui_font, 11, "bold"), fg_color=C_SUCCESS_BTN, hover_color=C_SUCCESS_HOVER)
    btn_mem_import.pack(side="right")

    mem_cards_scroll = ctk.CTkScrollableFrame(tab_memory, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    mem_cards_scroll.grid(row=1, column=0, sticky="nsew", pady=(0, 6))

    def _toggle_card_raw_json(json_box: Any, toggle_btn: Any, raw_text: str, state_dict: Dict[str, bool]) -> None:
        if state_dict["open"]:
            json_box.pack_forget()
            toggle_btn.configure(text="展开原始 JSON ▾")
            state_dict["open"] = False
        else:
            json_box.configure(state="normal")
            json_box.delete("1.0", "end")
            json_box.insert("1.0", raw_text)
            json_box.configure(state="disabled")
            json_box.pack(fill="x", padx=10, pady=(4, 8))
            toggle_btn.configure(text="收起原始 JSON ▴")
            state_dict["open"] = True

    def refresh_memory_cards() -> None:
        for child in mem_cards_scroll.winfo_children():
            child.destroy()

        kind_f = var_mem_kind.get()
        char_f = var_mem_char.get().strip().lower()
        q_f = var_mem_query.get().strip().lower()

        matched: List[Dict[str, Any]] = []
        for r in controller.memory.records:
            if kind_f != "all" and r.get("kind") != kind_f:
                continue
            rc = str(r.get("character", "*")).strip().lower()
            if char_f and rc not in (char_f, "*"):
                continue
            blob = json.dumps(r, ensure_ascii=False).lower()
            if q_f and q_f not in blob:
                continue
            matched.append(r)

        if not matched:
            ctk.CTkLabel(
                mem_cards_scroll,
                text="没有符合当前筛选条件的记忆记录。",
                font=(ui_font, 13),
                text_color=C_MUTED,
            ).pack(pady=24)
            return

        for rec in matched:
            is_mistake = rec.get("kind") == "mistake"
            card_bg = C_WARN_BG if is_mistake else C_PASS_BG
            card_border = C_WARN_BORDER if is_mistake else C_PASS_BORDER
            badge_color = C_WARN_TEXT if is_mistake else C_PASS_TEXT

            card = ctk.CTkFrame(mem_cards_scroll, fg_color=card_bg, border_width=1, border_color=card_border, corner_radius=12)
            card.pack(fill="x", padx=6, pady=(0, 6))

            top_row = ctk.CTkFrame(card, fg_color="transparent")
            top_row.pack(fill="x", padx=10, pady=(8, 3))

            rid = rec.get("id", "?")
            kind_zh = "🛡️ 错题防复发" if is_mistake else "✨ 好动作参考"
            scope_raw = str(rec.get("character", "*"))
            scope_zh = "🌐 全局通用" if scope_raw == "*" else f"👤 角色限定: {scope_raw}"
            cat_raw = str(rec.get("category", ""))
            cat_zh = CATEGORY_LABELS_ZH.get(cat_raw, cat_raw)

            ctk.CTkLabel(
                top_row,
                text=f"[{rid}]  {kind_zh}   ·   {scope_zh}   ·   维度: {cat_zh}",
                font=(ui_font, 12, "bold"),
                text_color=badge_color,
                anchor="w",
            ).pack(side="left")

            json_box = tk.Text(card, height=6, wrap="word", font=(mono_font, 10), bg="#FFFFFF", fg="#262335", relief="flat", bd=1, highlightthickness=1, highlightbackground="#E4D9F2")
            toggle_state = {"open": False}
            raw_json_str = json.dumps(rec, ensure_ascii=False, indent=2)

            btn_raw = ctk.CTkButton(
                top_row,
                text="展开原始 JSON ▾",
                width=110,
                height=24,
                font=(ui_font, 10),
                fg_color=C_CARD,
                hover_color=C_BORDER,
                border_width=1,
                border_color=C_BORDER,
                text_color=C_TEXT,
            )
            btn_raw.configure(command=lambda jb=json_box, b=btn_raw, rj=raw_json_str, st=toggle_state: _toggle_card_raw_json(jb, b, rj, st))
            btn_raw.pack(side="right")

            lines: List[str] = []
            if is_mistake:
                trgs = ", ".join(rec.get("triggers", []))
                lines.append(f"触发词：{trgs}")
                if rec.get("require_any_companion"):
                    lines.append(f"建议搭配词：{', '.join(rec.get('require_any_companion', []))}")
                if rec.get("conflict_pair"):
                    lines.append(f"冲突组合：{' + '.join(rec.get('conflict_pair', []))}")
                if rec.get("reason"):
                    lines.append(f"原因说明：{rec.get('reason')}")
                if rec.get("fix"):
                    lines.append(f"修正建议：{rec.get('fix')}")
                if rec.get("bad_example"):
                    lines.append(f"❌ 易崩写法：{rec.get('bad_example')}")
                if rec.get("good_example"):
                    lines.append(f"✅ 参考写法：{rec.get('good_example')}")
            else:
                kws = ", ".join(rec.get("keywords", []))
                tags_str = ", ".join(rec.get("tags", []))
                lines.append(f"命中关键词：{kws}")
                lines.append(f"动作标签：{tags_str}")
                if rec.get("note"):
                    lines.append(f"适用说明：{rec.get('note')}")

            body_lbl = ctk.CTkLabel(
                card,
                text="\n".join(lines),
                font=(ui_font, 11),
                text_color=C_TEXT,
                justify="left",
                anchor="w",
                wraplength=980,
            )
            body_lbl.pack(fill="x", padx=10, pady=(0, 8))
            bind_auto_wrap(body_lbl, container_widget=card, min_wrap=420, padding=28)

    # 底部双录入卡片
    mem_forms = ctk.CTkFrame(tab_memory, fg_color="transparent")
    mem_forms.grid(row=2, column=0, sticky="ew", pady=(0, 2))
    mem_forms.grid_columnconfigure(0, weight=1)
    mem_forms.grid_columnconfigure(1, weight=1)

    card_m = ctk.CTkFrame(mem_forms, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    card_m.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
    ctk.CTkLabel(card_m, text="快速录入错题 (Mistake)", font=(ui_font, 12, "bold"), text_color=C_TEXT).pack(anchor="w", padx=10, pady=(8, 4))

    var_m_char = ctk.StringVar(value="*")
    var_m_cat = ctk.StringVar(value="limbs_spatial")
    var_m_triggers = ctk.StringVar(value="")
    var_m_companions = ctk.StringVar(value="")
    var_m_fix = ctk.StringVar(value="")
    var_m_reason = ctk.StringVar(value="")

    m_grid = ctk.CTkFrame(card_m, fg_color="transparent")
    m_grid.pack(fill="x", padx=10)
    m_grid.grid_columnconfigure(1, weight=1)
    for r_i, (label, var, ph) in enumerate([
        ("角色 (*=全局)", var_m_char, "* 或 char-lan"),
        ("触发词 (逗号)", var_m_triggers, "例如: spread legs"),
        ("搭配词 (可选)", var_m_companions, "缺任一词时提示参考"),
        ("修正建议", var_m_fix, "明确怎么改写效果更稳"),
        ("踩坑原因", var_m_reason, "说明之前为什么容易崩"),
    ]):
        ctk.CTkLabel(m_grid, text=label, font=(ui_font, 11), text_color=C_TEXT).grid(row=r_i, column=0, sticky="w", pady=2, padx=(0, 6))
        ctk.CTkEntry(m_grid, textvariable=var, placeholder_text=ph, font=(ui_font, 11), height=26, fg_color=C_CARD_ALT, border_color=C_BORDER).grid(row=r_i, column=1, sticky="ew", pady=2)
    ctk.CTkLabel(m_grid, text="维度分类", font=(ui_font, 11), text_color=C_TEXT).grid(row=5, column=0, sticky="w", pady=2, padx=(0, 6))
    ctk.CTkOptionMenu(
        m_grid,
        variable=var_m_cat,
        values=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere", "global"],
        font=(mono_font, 10),
        height=26,
        fg_color=C_PRIMARY_BTN,
        button_color=C_PRIMARY_HOVER,
    ).grid(row=5, column=1, sticky="ew", pady=2)
    btn_add_mistake = ctk.CTkButton(card_m, text="➕ 保存到错题本", height=30, font=(ui_font, 11, "bold"), fg_color=C_PRIMARY_BTN, hover_color=C_PRIMARY_HOVER)
    btn_add_mistake.pack(anchor="e", padx=10, pady=(6, 8))

    card_g = ctk.CTkFrame(mem_forms, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    card_g.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
    ctk.CTkLabel(card_g, text="快速录入好动作 (Good Pose)", font=(ui_font, 12, "bold"), text_color=C_TEXT).pack(anchor="w", padx=10, pady=(8, 4))

    var_g_char = ctk.StringVar(value="*")
    var_g_cat = ctk.StringVar(value="limbs_spatial")
    var_g_kw = ctk.StringVar(value="")
    var_g_tags = ctk.StringVar(value="")
    var_g_note = ctk.StringVar(value="")

    g_grid = ctk.CTkFrame(card_g, fg_color="transparent")
    g_grid.pack(fill="x", padx=10)
    g_grid.grid_columnconfigure(1, weight=1)
    for r_i, (label, var, ph) in enumerate([
        ("角色 (*=全局)", var_g_char, "* 或 char-yi"),
        ("检索词 (逗号)", var_g_kw, "如: 坐姿, 单手撑床"),
        ("动作标签 (逗号)", var_g_tags, "如: leaning back, one hand supporting"),
        ("适用说明", var_g_note, "适用场景与衔接注意事项"),
    ]):
        ctk.CTkLabel(g_grid, text=label, font=(ui_font, 11), text_color=C_TEXT).grid(row=r_i, column=0, sticky="w", pady=2, padx=(0, 6))
        ctk.CTkEntry(g_grid, textvariable=var, placeholder_text=ph, font=(ui_font, 11), height=26, fg_color=C_CARD_ALT, border_color=C_BORDER).grid(row=r_i, column=1, sticky="ew", pady=2)
    ctk.CTkLabel(g_grid, text="维度分类", font=(ui_font, 11), text_color=C_TEXT).grid(row=4, column=0, sticky="w", pady=2, padx=(0, 6))
    ctk.CTkOptionMenu(
        g_grid,
        variable=var_g_cat,
        values=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere"],
        font=(mono_font, 10),
        height=26,
        fg_color=C_PRIMARY_BTN,
        button_color=C_PRIMARY_HOVER,
    ).grid(row=4, column=1, sticky="ew", pady=2)
    btn_add_good = ctk.CTkButton(card_g, text="➕ 保存到好动作库", height=30, font=(ui_font, 11, "bold"), fg_color=C_SUCCESS_BTN, hover_color=C_SUCCESS_HOVER)
    btn_add_good.pack(anchor="e", padx=10, pady=(6, 8))

    def on_import_memory() -> None:
        fpath = filedialog.askopenfilename(
            title="选择以前记录的错题/好动作文件",
            initialdir=str(core.BASE_RUNTIME_DIR),
            filetypes=[("JSONL / JSON", "*.jsonl *.json"), ("所有文件", "*.*")],
        )
        if not fpath:
            return
        try:
            added, skipped = controller.import_memory_file(Path(fpath))
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))
            return
        refresh_memory_cards()
        messagebox.showinfo("导入完成", f"新增 {added} 条记忆，跳过重复 {skipped} 条。\n已写入: {controller.memory.path}")

    def on_add_mistake() -> None:
        if not var_m_triggers.get().strip() or not var_m_fix.get().strip() or not var_m_reason.get().strip():
            messagebox.showwarning("字段缺失", "触发词、修正建议、踩坑原因均不能为空。")
            return
        rec: Dict[str, Any] = {
            "kind": "mistake",
            "character": var_m_char.get().strip() or "*",
            "category": var_m_cat.get(),
            "triggers": core.split_tags(var_m_triggers.get()),
            "fix": var_m_fix.get().strip(),
            "reason": var_m_reason.get().strip(),
        }
        if var_m_companions.get().strip():
            rec["require_any_companion"] = core.split_tags(var_m_companions.get())
        saved = controller.memory.append(rec)
        var_m_triggers.set("")
        var_m_companions.set("")
        var_m_fix.set("")
        var_m_reason.set("")
        refresh_memory_cards()
        messagebox.showinfo("已保存", f"错题 {saved['id']} 已写入 {controller.memory.path}")

    def on_add_good() -> None:
        if not var_g_kw.get().strip() or not var_g_tags.get().strip() or not var_g_note.get().strip():
            messagebox.showwarning("字段缺失", "检索词、动作标签、适用说明均不能为空。")
            return
        rec = {
            "kind": "good_pose",
            "character": var_g_char.get().strip() or "*",
            "category": var_g_cat.get(),
            "keywords": core.split_tags(var_g_kw.get()),
            "tags": core.split_tags(var_g_tags.get()),
            "note": var_g_note.get().strip(),
        }
        saved = controller.memory.append(rec)
        var_g_kw.set("")
        var_g_tags.set("")
        var_g_note.set("")
        refresh_memory_cards()
        messagebox.showinfo("已保存", f"好动作 {saved['id']} 已写入 {controller.memory.path}")

    btn_mem_refresh.configure(command=refresh_memory_cards)
    btn_mem_import.configure(command=on_import_memory)
    btn_add_mistake.configure(command=on_add_mistake)
    btn_add_good.configure(command=on_add_good)

    # ==================================================================
    # Tab 3: 多角色档案 + 独立「私密外貌词」管理区
    # ==================================================================
    chars_scroll = ctk.CTkScrollableFrame(tab_chars, fg_color="transparent")
    chars_scroll.pack(fill="both", expand=True)

    priv_mgr_body = make_card(
        chars_scroll,
        "独立「私密外貌词」管理区 (private_appearance.json)",
        f"配置文件: {controller.private_path.name}",
        border_color=C_PRIV_BORDER,
        fg_color=C_CARD,
    )

    priv_explain = ctk.CTkLabel(
        priv_mgr_body,
        text=(
            "说明：此处管理您的独立私密外貌词（默认全局 * 选项为 (narrow waist:1.6), (petite:1.7)，会与当前角色专属词自动合并拼入身份层）。\n"
            "已修复编辑后切换作用域、开关脱敏遮罩或重新打包时外貌词被清空的问题；编辑后会自动保存，也可随时手动点击保存。"
        ),
        font=(ui_font, 11),
        text_color=C_MUTED,
        justify="left",
        anchor="w",
        wraplength=980,
    )
    priv_explain.pack(fill="x", pady=(0, 8))
    bind_auto_wrap(priv_explain, container_widget=priv_mgr_body, min_wrap=440, padding=28)

    var_priv_scope = ctk.StringVar(value="*")
    var_priv_enabled = ctk.BooleanVar(value=True)
    var_priv_mask = ctk.BooleanVar(value=False)
    var_priv_note = ctk.StringVar(value="")

    priv_ctrl_row = ctk.CTkFrame(priv_mgr_body, fg_color="transparent")
    priv_ctrl_row.pack(fill="x", pady=(0, 6))

    ctk.CTkLabel(priv_ctrl_row, text="选择作用域:", font=(ui_font, 11, "bold"), text_color=C_TEXT).pack(side="left", padx=(0, 8))
    opt_priv_scope = ctk.CTkOptionMenu(
        priv_ctrl_row,
        variable=var_priv_scope,
        values=controller.list_private_scopes(),
        width=170,
        height=28,
        font=(mono_font, 11),
        fg_color=C_PRIMARY_BTN,
        button_color=C_PRIMARY_HOVER,
    )
    opt_priv_scope.pack(side="left", padx=(0, 16))

    sw_priv_enabled = ctk.CTkSwitch(
        priv_ctrl_row,
        text="启用该作用域私密外貌词",
        variable=var_priv_enabled,
        font=(ui_font, 11, "bold"),
        text_color=C_TEXT,
        progress_color=C_PRIMARY_BTN,
    )
    sw_priv_enabled.pack(side="left", padx=(0, 16))

    sw_priv_mask = ctk.CTkSwitch(
        priv_ctrl_row,
        text="防窥屏脱敏遮罩",
        variable=var_priv_mask,
        font=(ui_font, 11),
        text_color=C_MUTED,
        progress_color=C_PRIMARY_BTN,
    )
    sw_priv_mask.pack(side="left")

    lbl_priv_save_status = ctk.CTkLabel(priv_ctrl_row, text="● 已同步", font=(ui_font, 10), text_color=C_PASS_TEXT)
    lbl_priv_save_status.pack(side="right", padx=(8, 0))

    ctk.CTkLabel(priv_mgr_body, text="私密外貌词标签（英文逗号分隔；全局 * 默认为 (narrow waist:1.6), (petite:1.7)）:", font=(ui_font, 11, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", pady=(2, 3))
    txt_priv_tags = ctk.CTkTextbox(priv_mgr_body, height=84, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, text_color=C_TEXT)
    txt_priv_tags.pack(fill="x", pady=(0, 6))

    priv_note_row = ctk.CTkFrame(priv_mgr_body, fg_color="transparent")
    priv_note_row.pack(fill="x", pady=(0, 6))
    ctk.CTkLabel(priv_note_row, text="备注:", font=(ui_font, 11), text_color=C_TEXT).pack(side="left", padx=(0, 8))
    ent_priv_note = ctk.CTkEntry(priv_note_row, textvariable=var_priv_note, height=28, font=(ui_font, 11), fg_color=C_CARD_ALT, border_color=C_BORDER, placeholder_text="记录该私密外貌词用途")
    ent_priv_note.pack(side="left", fill="x", expand=True)

    priv_footer_row = ctk.CTkFrame(priv_mgr_body, fg_color="transparent")
    priv_footer_row.pack(fill="x", pady=(2, 0))

    lbl_priv_effective = ctk.CTkLabel(priv_footer_row, text="", font=(mono_font, 10), text_color=C_ACCENT, justify="left", anchor="w", wraplength=660)
    lbl_priv_effective.pack(side="left", fill="x", expand=True, padx=(0, 10))
    bind_auto_wrap(lbl_priv_effective, container_widget=priv_footer_row, min_wrap=280, padding=320)

    btn_save_private = ctk.CTkButton(
        priv_footer_row,
        text="💾 保存并同步到工作台",
        height=34,
        width=184,
        font=(ui_font, 11, "bold"),
        fg_color=C_SUCCESS_BTN,
        hover_color=C_SUCCESS_HOVER,
    )
    btn_save_private.pack(side="right")

    btn_reset_private_default = ctk.CTkButton(
        priv_footer_row,
        text="↩ 恢复默认词",
        height=34,
        width=112,
        font=(ui_font, 11),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_reset_private_default.pack(side="right", padx=(0, 8))

    priv_form_state: Dict[str, Any] = {
        "scope": "*",
        "raw_tags": "",
        "loading": False,
        "dirty": False,
        "autosave_after_id": None,
    }

    def _refresh_effective_label(scope_key: str) -> None:
        target_cid = var_char.get() if scope_key == "*" else scope_key
        eff = controller.get_effective_private_tags(target_cid, use_private=True)
        if var_priv_mask.get() and eff:
            lbl_priv_effective.configure(text=f"[{target_cid}] 合并后私密词: (已开启防窥屏遮罩)")
        else:
            lbl_priv_effective.configure(text=f"[{target_cid}] 合并后生效私密词 (* + {target_cid}): {eff or '(空)'}")

    def load_private_scope_into_form(scope_key: str) -> None:
        priv_form_state["loading"] = True
        try:
            entry = controller.get_private_entry(scope_key)
            priv_form_state["scope"] = scope_key
            var_priv_enabled.set(bool(entry.get("enabled", True)))
            var_priv_note.set(str(entry.get("note", "")))
            raw_tags = str(entry.get("tags", ""))
            priv_form_state["raw_tags"] = raw_tags

            txt_priv_tags.configure(state="normal")
            txt_priv_tags.delete("1.0", "end")
            if var_priv_mask.get() and raw_tags:
                masked = ", ".join(("*" * min(8, max(3, len(t)))) for t in core.split_tags(raw_tags))
                txt_priv_tags.insert("1.0", masked)
                txt_priv_tags.configure(state="disabled")
            else:
                txt_priv_tags.insert("1.0", raw_tags)

            priv_form_state["dirty"] = False
            lbl_priv_save_status.configure(text="● 已保存到本地", text_color=C_PASS_TEXT)
            _refresh_effective_label(scope_key)
        finally:
            priv_form_state["loading"] = False

    def persist_current_private_form(show_popup: bool = False, show_error: bool = True) -> bool:
        pending_id = priv_form_state.get("autosave_after_id")
        if pending_id:
            try:
                root.after_cancel(pending_id)
            except Exception:
                pass
            priv_form_state["autosave_after_id"] = None

        scope_k = str(priv_form_state.get("scope") or var_priv_scope.get())
        if var_priv_mask.get():
            raw_tags = str(priv_form_state.get("raw_tags", ""))
        else:
            raw_tags = txt_priv_tags.get("1.0", "end-1c").strip()
            priv_form_state["raw_tags"] = raw_tags

        try:
            controller.save_private_entry(
                scope_key=scope_k,
                enabled=bool(var_priv_enabled.get()),
                tags=raw_tags,
                note=var_priv_note.get(),
            )
        except Exception as exc:
            lbl_priv_save_status.configure(text="● 校验未通过（保留当前编辑内容）", text_color=C_ERR_TEXT)
            if show_error:
                messagebox.showerror("私密外貌词校验失败", str(exc))
            return False

        priv_form_state["dirty"] = False
        lbl_priv_save_status.configure(text="● 已保存到本地", text_color=C_PASS_TEXT)
        _refresh_effective_label(scope_k)
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()
        if show_popup:
            messagebox.showinfo("已保存", f"已保存 [{scope_k}] 私密外貌词到：\n{controller.private_path}")
        return True

    def _schedule_private_autosave(*_args: Any) -> None:
        if priv_form_state.get("loading"):
            return
        if not var_priv_mask.get():
            priv_form_state["raw_tags"] = txt_priv_tags.get("1.0", "end-1c").strip()
        priv_form_state["dirty"] = True
        lbl_priv_save_status.configure(text="● 正在保存...", text_color=C_WARN_TEXT)
        pending_id = priv_form_state.get("autosave_after_id")
        if pending_id:
            try:
                root.after_cancel(pending_id)
            except Exception:
                pass
        priv_form_state["autosave_after_id"] = root.after(450, lambda: persist_current_private_form(show_popup=False, show_error=False))

    def on_priv_mask_toggle() -> None:
        if var_priv_mask.get():
            raw = txt_priv_tags.get("1.0", "end-1c").strip()
            priv_form_state["raw_tags"] = raw
            txt_priv_tags.configure(state="normal")
            txt_priv_tags.delete("1.0", "end")
            masked = ", ".join(("*" * min(8, max(3, len(t)))) for t in core.split_tags(raw)) if raw else ""
            if masked:
                txt_priv_tags.insert("1.0", masked)
            txt_priv_tags.configure(state="disabled")
        else:
            txt_priv_tags.configure(state="normal")
            txt_priv_tags.delete("1.0", "end")
            txt_priv_tags.insert("1.0", str(priv_form_state.get("raw_tags", "")))
        _refresh_effective_label(str(priv_form_state.get("scope") or var_priv_scope.get()))

    def on_priv_scope_selected(new_scope: str) -> None:
        old_scope = str(priv_form_state.get("scope") or new_scope)
        if old_scope != new_scope and priv_form_state.get("dirty"):
            if not persist_current_private_form(show_popup=False, show_error=True):
                var_priv_scope.set(old_scope)
                return
        load_private_scope_into_form(new_scope)

    def on_save_private() -> None:
        persist_current_private_form(show_popup=True, show_error=True)

    def on_reset_private_default() -> None:
        priv_form_state["dirty"] = False
        var_priv_scope.set("*")
        controller.save_private_entry(
            scope_key="*",
            enabled=True,
            tags=core.DEFAULT_PRIVATE_GLOBAL_TAGS,
            note="默认全局私密外貌词（所有角色通用，可随时在角色档案页开关或修改）",
        )
        load_private_scope_into_form("*")
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()
        messagebox.showinfo("已恢复默认", f"已恢复全局 (*) 默认选项：\n{core.DEFAULT_PRIVATE_GLOBAL_TAGS}")

    opt_priv_scope.configure(command=on_priv_scope_selected)
    sw_priv_enabled.configure(command=lambda: persist_current_private_form(show_popup=False, show_error=True))
    sw_priv_mask.configure(command=on_priv_mask_toggle)
    btn_save_private.configure(command=on_save_private)
    btn_reset_private_default.configure(command=on_reset_private_default)
    txt_priv_tags.bind("<KeyRelease>", _schedule_private_autosave)
    txt_priv_tags.bind("<FocusOut>", lambda _e: persist_current_private_form(show_popup=False, show_error=False) if priv_form_state.get("dirty") else None)
    ent_priv_note.bind("<KeyRelease>", _schedule_private_autosave)
    ent_priv_note.bind("<FocusOut>", lambda _e: persist_current_private_form(show_popup=False, show_error=False) if priv_form_state.get("dirty") else None)

    def goto_private_manager() -> None:
        if priv_form_state.get("dirty"):
            persist_current_private_form(show_popup=False, show_error=False)
        tabview.set(TAB3_NAME)
        cid = var_char.get()
        cid_entry = controller.get_private_entry(cid)
        target_scope = cid if str(cid_entry.get("tags", "")).strip() else "*"
        if target_scope in controller.list_private_scopes():
            var_priv_scope.set(target_scope)
            load_private_scope_into_form(target_scope)

    btn_goto_private.configure(command=goto_private_manager)

    def on_tab_changed() -> None:
        if priv_form_state.get("dirty"):
            persist_current_private_form(show_popup=False, show_error=False)
        refresh_private_quick_banner()

    tabview.configure(command=on_tab_changed)

    def on_window_close() -> None:
        if priv_form_state.get("dirty"):
            persist_current_private_form(show_popup=False, show_error=False)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_window_close)

    # --- 卡片 B: 四大正式角色档案卡片展示 ---
    chars_body = make_card(
        chars_scroll,
        "四大正式角色公开外貌与专属防串负向",
        "支持导入页面 localStorage JSON 覆盖（自动忽略 bodyType）",
    )

    char_btn_row = ctk.CTkFrame(chars_body, fg_color="transparent")
    char_btn_row.pack(fill="x", pady=(0, 8))

    ctk.CTkLabel(
        char_btn_row,
        text="说明：仅锁定人物角色卡与外貌词（char-yi 保留 blunt bangs 例外），其余姿态/构图由 AI 自由发挥。",
        font=(ui_font, 11),
        text_color=C_MUTED,
    ).pack(side="left")

    btn_load_ls = ctk.CTkButton(
        char_btn_row,
        text="📂 导入页面 localStorage JSON 覆盖",
        height=30,
        font=(ui_font, 11, "bold"),
        fg_color=C_PRIMARY_BTN,
        hover_color=C_PRIMARY_HOVER,
    )
    btn_load_ls.pack(side="right")

    chars_cards_container = ctk.CTkFrame(chars_body, fg_color="transparent")
    chars_cards_container.pack(fill="x")

    def refresh_chars_view() -> None:
        for child in chars_cards_container.winfo_children():
            child.destroy()

        for cid, prof in controller.chars.items():
            cc = ctk.CTkFrame(chars_cards_container, fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, corner_radius=12)
            cc.pack(fill="x", pady=(0, 6))
            ctk.CTkLabel(
                cc,
                text=f"👤 {prof.get('name')} ({cid})   ·   来源: {prof.get('source', 'builtin')}   ·   默认服装: {prof.get('default_outfit')}",
                font=(ui_font, 12, "bold"),
                text_color=C_ACCENT,
                anchor="w",
            ).pack(fill="x", padx=10, pady=(8, 3))

            detail_txt = (
                f"公开外貌层：{prof.get('identity_layer', '')}\n"
                f"专属防串负向：{prof.get('forbidden_tags', '')}\n"
                f"备注：{prof.get('notes', '')}"
            )
            dlbl = ctk.CTkLabel(cc, text=detail_txt, font=(ui_font, 11), text_color=C_TEXT, justify="left", anchor="w", wraplength=980)
            dlbl.pack(fill="x", padx=10, pady=(0, 8))
            bind_auto_wrap(dlbl, container_widget=cc, min_wrap=420, padding=28)

        opt_priv_scope.configure(values=controller.list_private_scopes())

    def on_load_localstorage() -> None:
        if priv_form_state.get("dirty"):
            persist_current_private_form(show_popup=False, show_error=False)
        fpath = filedialog.askopenfilename(
            title="选择从页面 localStorage 导出的 JSON 配置文件",
            initialdir=str(core.BASE_RUNTIME_DIR),
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not fpath:
            return
        try:
            controller.reload_all(localstorage_path=fpath)
        except Exception as exc:
            messagebox.showerror("加载失败", str(exc))
            return
        refresh_char_dropdowns()
        refresh_chars_view()
        load_private_scope_into_form(var_priv_scope.get())
        messagebox.showinfo("已应用覆盖", f"已按页面实际配置加载角色档案（已自动忽略 bodyType）：\n{fpath}")

    btn_load_ls.configure(command=on_load_localstorage)

    # --- 卡片 C: 服装预设库检索 & 备份包提取（隔离 _私密区，跳过 0 bytes 与 .crswap） ---
    outfits_mgr_body = make_card(
        chars_scroll,
        "服装预设库 · 检索与备份包提取 (outfit_presets.json)",
        "自动跳过 0 bytes / .crswap · 合集/_私密区 隔离存放",
        border_color=C_BORDER,
    )

    outfit_ctrl = ctk.CTkFrame(outfits_mgr_body, fg_color="transparent")
    outfit_ctrl.pack(fill="x", pady=(0, 6))

    var_tab3_outfit_q = ctk.StringVar(value="")
    var_tab3_outfit_priv = ctk.BooleanVar(value=False)

    ctk.CTkLabel(outfit_ctrl, text="关键词检索:", font=(ui_font, 11, "bold"), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ent_tab3_outfit_q = ctk.CTkEntry(
        outfit_ctrl,
        textvariable=var_tab3_outfit_q,
        width=210,
        height=28,
        placeholder_text="输入名称/风格/英文词（如 女仆/JK/毛衣）",
        font=(ui_font, 11),
        fg_color=C_CARD_ALT,
        border_color=C_BORDER,
    )
    ent_tab3_outfit_q.pack(side="left", padx=(0, 8))

    btn_tab3_outfit_search = ctk.CTkButton(outfit_ctrl, text="🔍 检索", width=72, height=28, font=(ui_font, 11, "bold"), fg_color=C_PRIMARY_BTN, hover_color=C_PRIMARY_HOVER)
    btn_tab3_outfit_search.pack(side="left", padx=(0, 10))

    sw_tab3_outfit_priv = ctk.CTkSwitch(
        outfit_ctrl,
        text="显示 _私密区隔离服装",
        variable=var_tab3_outfit_priv,
        font=(ui_font, 11),
        text_color=C_MUTED,
        progress_color=C_PRIMARY_BTN,
    )
    sw_tab3_outfit_priv.pack(side="left", padx=(0, 10))

    btn_import_dir = ctk.CTkButton(
        outfit_ctrl,
        text="📂 扫描《可爱》目录",
        width=136,
        height=28,
        font=(ui_font, 11, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_import_dir.pack(side="right", padx=(6, 0))

    btn_import_zip = ctk.CTkButton(
        outfit_ctrl,
        text="📥 导入备份包 (.zip)",
        width=142,
        height=28,
        font=(ui_font, 11, "bold"),
        fg_color=C_SUCCESS_BTN,
        hover_color=C_SUCCESS_HOVER,
    )
    btn_import_zip.pack(side="right")

    lbl_outfit_stats = ctk.CTkLabel(outfits_mgr_body, text="", font=(ui_font, 11), text_color=C_ACCENT, anchor="w", justify="left")
    lbl_outfit_stats.pack(fill="x", pady=(0, 6))

    outfits_list_box = ctk.CTkFrame(outfits_mgr_body, fg_color="transparent")
    outfits_list_box.pack(fill="x")

    def apply_outfit_to_workbench(oid: str, is_priv: bool) -> None:
        if is_priv:
            var_include_priv_outfits.set(True)
        var_outfit_search.set("")
        var_custom_outfit.set("")
        filter_outfit_dropdown(select_first=False)
        if oid in outfit_id_to_label:
            var_outfit.set(outfit_id_to_label[oid])
        refresh_char_and_outfit_info()
        sync_prompt_preview_from_pose()
        tabview.set(TAB1_NAME)

    def refresh_outfits_catalog() -> None:
        for child in outfits_list_box.winfo_children():
            child.destroy()

        pub_cnt = len(controller.outfit_store.public_outfits) + len(core.OUTFIT_PRESETS)
        priv_cnt = len(controller.outfit_store.private_outfits)
        inc_priv = bool(var_tab3_outfit_priv.get())
        hits = controller.search_outfits(query=var_tab3_outfit_q.get().strip(), include_private=inc_priv)
        lbl_outfit_stats.configure(
            text=f"公共服装库: {pub_cnt} 条（{controller.outfit_path.name}）  |  "
                 f"_私密区隔离库: {priv_cnt} 条（{controller.private_outfit_path.name}）  |  "
                 f"当前命中: {len(hits)} 条（界面最多展示前 40 条）"
        )

        if not hits:
            ctk.CTkLabel(outfits_list_box, text="未检索到匹配的服装预设。", font=(ui_font, 12), text_color=C_MUTED).pack(pady=12)
            return

        for item in hits[:40]:
            is_priv = bool(item.get("is_private"))
            oc = ctk.CTkFrame(
                outfits_list_box,
                fg_color=C_PRIV_BG if is_priv else C_CARD_ALT,
                border_width=1,
                border_color=C_PRIV_BORDER if is_priv else C_BORDER,
                corner_radius=10,
            )
            oc.pack(fill="x", pady=(0, 5))
            top = ctk.CTkFrame(oc, fg_color="transparent")
            top.pack(fill="x", padx=10, pady=(6, 2))

            badge = "🔒 [_私密区隔离] " if is_priv else "👗 "
            ctk.CTkLabel(
                top,
                text=f"{badge}{item.get('name')}   ({item.get('id')})   ·   {item.get('style', '')}",
                font=(ui_font, 11, "bold"),
                text_color=C_ACCENT if is_priv else C_TEXT,
                anchor="w",
            ).pack(side="left")

            ctk.CTkButton(
                top,
                text="选用到工作台 →",
                width=114,
                height=24,
                font=(ui_font, 10, "bold"),
                fg_color=C_PRIMARY_BTN,
                hover_color=C_PRIMARY_HOVER,
                command=lambda target_id=item["id"], priv_flag=is_priv: apply_outfit_to_workbench(target_id, priv_flag),
            ).pack(side="right")

            olbl = ctk.CTkLabel(
                oc,
                text=f"服装词: {item.get('outfit_layer', '')}\n来源: {item.get('source', '')}",
                font=(mono_font, 10),
                text_color=C_MUTED,
                justify="left",
                anchor="w",
                wraplength=960,
            )
            olbl.pack(fill="x", padx=10, pady=(0, 6))
            bind_auto_wrap(olbl, container_widget=oc, min_wrap=400, padding=28)

    def _run_outfit_import(src_path: Path) -> None:
        try:
            rep = controller.import_outfits_from_source(src_path)
        except Exception as exc:
            messagebox.showerror("提取服装预设失败", str(exc))
            return
        refresh_char_dropdowns()
        refresh_outfits_catalog()
        st = rep["stats"]
        messagebox.showinfo(
            "服装词与预设提取完成",
            f"来源: {st['source_path']}\n"
            f"自动跳过: 0 bytes 空文件 {st['skipped_zero_byte']} 个 / .crswap 临时文件 {st['skipped_crswap']} 个\n"
            f"公共服装库: +{rep['public_added']} 新增 / {rep['public_updated']} 更新 / 共 {rep['public_total']} 条\n"
            f"_私密区隔离库: +{rep['private_added']} 新增 / {rep['private_updated']} 更新 / 共 {rep['private_total']} 条（独立存放）",
        )

    def on_import_zip_click() -> None:
        fpath = filedialog.askopenfilename(
            title="选择《可爱项目-备份适配包.zip》",
            initialdir=str(core.BASE_RUNTIME_DIR.parent),
            filetypes=[("ZIP 压缩包", "*.zip"), ("所有文件", "*.*")],
        )
        if fpath:
            _run_outfit_import(Path(fpath))

    def on_import_dir_click() -> None:
        dpath = filedialog.askdirectory(
            title="选择《可爱》项目根目录",
            initialdir=str(core.BASE_RUNTIME_DIR.parent),
        )
        if dpath:
            _run_outfit_import(Path(dpath))

    btn_tab3_outfit_search.configure(command=refresh_outfits_catalog)
    ent_tab3_outfit_q.bind("<Return>", lambda _e: refresh_outfits_catalog())
    sw_tab3_outfit_priv.configure(command=refresh_outfits_catalog)
    btn_import_zip.configure(command=on_import_zip_click)
    btn_import_dir.configure(command=on_import_dir_click)

    # ------------------------------------------------------------------
    # 后台任务消息轮询（线程安全更新 UI）
    # ------------------------------------------------------------------
    def poll_queue() -> None:
        try:
            while True:
                kind, payload = bg_queue.get_nowait()
                if kind == "gen_ok":
                    btn_generate.configure(state="normal")
                    res = payload
                    if res.get("status_summary"):
                        render_status_summary(res["status_summary"])
                    append_exec_log(
                        f"[出图+回读校验 PASS] prompt_id={res['prompt_id']} Seed={res['seed']} 角色={res['character']['name']}"
                    )
                    for v in res["verified_images"]:
                        append_exec_log(
                            f"  ✓ 已回读校验: {v['file']} | chunks={v['chunk_keys']} | nodes={v['workflow_node_count']}"
                        )
                        show_png_thumbnail(v["file"])
                    messagebox.showinfo(
                        "出图与元数据校验完成",
                        f"成功生成并验证 {len(res['verified_images'])} 张 PNG（prompt + workflow 双字段均通过）！",
                    )
                elif kind == "gen_err":
                    btn_generate.configure(state="normal")
                    append_exec_log(f"[出图失败]\n{payload}")
                    messagebox.showerror("ComfyUI 出图失败", str(payload))
        except queue.Empty:
            pass
        root.after(120, poll_queue)

    refresh_char_dropdowns()
    refresh_memory_cards()
    refresh_chars_view()
    refresh_outfits_catalog()
    load_private_scope_into_form(var_priv_scope.get())
    root.after(120, poll_queue)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(launch_desktop_app())
