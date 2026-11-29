#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dp_coach_app.py
===============
现代化纯本地桌面端（CustomTkinter 卡片式布局，无浏览器页面依赖）。
直接复用 工具/flex_demand_coach.py 的核心引擎：
- 四大正式角色档案（char-lan / char-yi / char-mari / char-hoshino）及专属防串词负向
- 严格隔离四角色共用的内置体型段（不读取、不打印、不展示、不增删、不拼接）
- 独立「私密外貌词」管理区（private_appearance.json，支持按角色/全局查看、编辑、开关）
- 五维度灵活动作拆解与多候选生成（防僵硬模板，每条长文本自动换行不截断）
- JSONL 错题与好动作记忆库（查看全文、检索、录入、从旧文件导入去重）
- 铁律审计（禁 upper body、禁新增体型/骨架/年龄词、跨角色防串词含 char-yi 的 blunt bangs 例外）
- ComfyUI 全链路出图（3 LoRA 串接 + extra_data.extra_pnginfo.workflow）+ 轮询 + 下载 + PNG chunk 双字段回读验证
- 完全兼容 PyInstaller 打包成独立 .exe 后外部读写数据文件与 outputs/ 目录

运行方式：
    python 工具/dp_coach_app.py
"""

from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 确保源码运行与 PyInstaller 打包后均可稳定导入 flex_demand_coach
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import flex_demand_coach as core  # noqa: E402


# ==============================================================================
# 1. 无头逻辑控制器（解耦 GUI，便于单元测试与后台线程安全调用）
# ==============================================================================

class CoachAppController:
    """封装记忆库、多角色档案、独立私密外貌词、五维度拆解、审计与 ComfyUI 全链路执行逻辑。"""

    def __init__(
        self,
        memory_path: Path = core.DEFAULT_MEMORY_PATH,
        profiles_path: Path = core.DEFAULT_PROFILES_PATH,
        private_path: Path = core.DEFAULT_PRIVATE_APPEARANCE_PATH,
        localstorage_path: Optional[str] = None,
    ):
        self.memory_path = Path(memory_path)
        self.profiles_path = Path(profiles_path)
        self.private_path = Path(private_path)
        self.localstorage_path = localstorage_path
        self.memory = core.MemoryBank(self.memory_path)
        self.private_store = core.PrivateAppearanceStore(self.private_path)
        self.chars, self.outfits = core.load_merged_profiles(self.profiles_path, self.localstorage_path)

    def reload_all(self, localstorage_path: Optional[str] = None) -> None:
        if localstorage_path is not None:
            self.localstorage_path = localstorage_path
        self.memory.load()
        self.private_store.load()
        self.chars, self.outfits = core.load_merged_profiles(self.profiles_path, self.localstorage_path)

    def get_locked_summary_lines(self) -> List[str]:
        l1, l2, l3 = core.FIXED_LORAS
        return [
            (
                f"底模与编码器: UNET {core.FIXED_MODELS['unet_name']}  |  "
                f"CLIP {core.FIXED_MODELS['clip_name']} ({core.FIXED_MODELS['clip_type']})  |  "
                f"VAE {core.FIXED_MODELS['vae_name']}"
            ),
            (
                f"三 LoRA 固定串联: "
                f"{l1['lora_name']} ({l1['strength_model']:.2f}/{l1['strength_clip']:.2f})  →  "
                f"{l2['lora_name']} ({l2['strength_model']:.2f}/{l2['strength_clip']:.2f})  →  "
                f"{l3['lora_name']} ({l3['strength_model']:.2f}/{l3['strength_clip']:.2f})"
            ),
            (
                f"采样与画幅铁律: KSampler {core.FIXED_SAMPLER['steps']}步 / CFG {core.FIXED_SAMPLER['cfg']} / "
                f"{core.FIXED_SAMPLER['sampler_name']} / {core.FIXED_SAMPLER['scheduler']} / denoise {core.FIXED_SAMPLER['denoise']}  |  "
                f"{core.FIXED_LATENT['width']}×{core.FIXED_LATENT['height']}  |  "
                f"禁 upper body  |  内置体型段严格隔离"
            ),
        ]

    def get_locked_summary(self) -> str:
        return "\n".join(self.get_locked_summary_lines())

    def list_character_keys(self) -> List[str]:
        return list(self.chars.keys())

    def list_outfit_keys(self) -> List[str]:
        return list(self.outfits.keys())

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
    ) -> Tuple[Dict[str, Any], str, str]:
        prof = core.resolve_character_profile(char_id, self.chars)
        oid, olayer = core.resolve_outfit_layer(prof, self.outfits, outfit_id, custom_outfit)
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
    ) -> Dict[str, Any]:
        prof, oid, olayer = self.resolve_char_and_outfit(char_id, outfit_id, custom_outfit)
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
    ) -> Tuple[core.AuditReport, str, str]:
        prof, _oid, olayer = self.resolve_char_and_outfit(char_id, outfit_id, custom_outfit)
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
        return report, full_pos, full_neg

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
    ) -> Dict[str, Any]:
        prof, oid, olayer = self.resolve_char_and_outfit(char_id, outfit_id, custom_outfit)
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


# ==============================================================================
# 2. 现代化 CustomTkinter 桌面客户端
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


def launch_desktop_app() -> int:
    _enable_windows_dpi_awareness()

    try:
        import customtkinter as ctk
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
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

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")

    # 设计系统色板（tuple = (light, dark) 自适应明暗主题）
    C_BG_APP = ("#F1F5F9", "#0B1120")
    C_CARD = ("#FFFFFF", "#131C2E")
    C_CARD_ALT = ("#F8FAFC", "#182338")
    C_BORDER = ("#CBD5E1", "#26344D")
    C_TEXT = ("#0F172A", "#F1F5F9")
    C_MUTED = ("#475569", "#94A3B8")
    C_ACCENT = ("#2563EB", "#38BDF8")
    C_PRIMARY_BTN = ("#2563EB", "#0284C7")
    C_PRIMARY_HOVER = ("#1D4ED8", "#0369A1")
    C_SUCCESS_BTN = ("#059669", "#10B981")
    C_SUCCESS_HOVER = ("#047857", "#059669")
    C_WARN_BG = ("#FEF3C7", "#2A200D")
    C_WARN_BORDER = ("#F59E0B", "#92400E")
    C_WARN_TEXT = ("#92400E", "#FCD34D")
    C_PRIV_BG = ("#EFF6FF", "#16243D")
    C_PRIV_BORDER = ("#3B82F6", "#1D4ED8")

    root = ctk.CTk()
    root.title("DP Coach Studio · 多角色动作拆解 / 私密外貌词 / 错题防复发 / ComfyUI 全链路验证")
    root.geometry("1460x920")
    root.minsize(1120, 740)
    root.configure(fg_color=C_BG_APP)

    bg_queue: queue.Queue[Tuple[str, Any]] = queue.Queue()

    def bind_auto_wrap(label_widget: Any, min_wrap: int = 280, padding: int = 36) -> None:
        """让卡片内所有长文本 Label 根据父容器实际宽度自动换行，绝不发生横向截断。"""
        def _on_resize(event: Any) -> None:
            w = max(min_wrap, int(event.width) - padding)
            try:
                label_widget.configure(wraplength=w)
            except Exception:
                pass
        label_widget.bind("<Configure>", _on_resize, add="+")

    # ------------------------------------------------------------------
    # 顶部 Header + 锁定铁律摘要卡片（多行自适应换行，绝不截断）
    # ------------------------------------------------------------------
    header_card = ctk.CTkFrame(
        root,
        fg_color=C_CARD,
        border_width=1,
        border_color=C_BORDER,
        corner_radius=12,
    )
    header_card.pack(fill="x", padx=14, pady=(12, 8))

    header_top = ctk.CTkFrame(header_card, fg_color="transparent")
    header_top.pack(fill="x", padx=16, pady=(10, 4))

    ctk.CTkLabel(
        header_top,
        text="DP Coach Studio · 提示词工程 & ComfyUI 全链路工作台",
        font=(ui_font, 16, "bold"),
        text_color=C_TEXT,
    ).pack(side="left")

    runtime_dir_lbl = ctk.CTkLabel(
        header_top,
        text=f"数据根目录: {core.BASE_RUNTIME_DIR}",
        font=(mono_font, 11),
        text_color=C_MUTED,
    )
    runtime_dir_lbl.pack(side="left", padx=(16, 0))

    theme_var = ctk.StringVar(value="深色")

    def on_theme_change(choice: str) -> None:
        ctk.set_appearance_mode("dark" if choice == "深色" else "light")
        _sync_treeview_colors()

    ctk.CTkSegmentedButton(
        header_top,
        values=["深色", "浅色"],
        variable=theme_var,
        command=on_theme_change,
        width=110,
        height=28,
        font=(ui_font, 12),
    ).pack(side="right")

    locked_lbl = ctk.CTkLabel(
        header_card,
        text=controller.get_locked_summary(),
        font=(mono_font, 11),
        text_color=C_ACCENT,
        justify="left",
        anchor="w",
    )
    locked_lbl.pack(fill="x", padx=16, pady=(0, 10))
    bind_auto_wrap(locked_lbl, min_wrap=600, padding=36)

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
    tabview.pack(fill="both", expand=True, padx=14, pady=(0, 12))
    tabview._segmented_button.configure(font=(ui_font, 13, "bold"), height=36)

    TAB1_NAME = "  1. 需求拆解与全链路出图  "
    TAB2_NAME = "  2. 错题与好动作记忆库 (JSONL)  "
    TAB3_NAME = "  3. 角色档案 & 私密外貌词  "

    tab_work = tabview.add(TAB1_NAME)
    tab_memory = tabview.add(TAB2_NAME)
    tab_chars = tabview.add(TAB3_NAME)

    # ==================================================================
    # Tab 1: 工作台（左右双 Scrollable 卡片列，零挤压、零截断）
    # ==================================================================
    tab_work.grid_columnconfigure(0, weight=4, minsize=460)
    tab_work.grid_columnconfigure(1, weight=6, minsize=560)
    tab_work.grid_rowconfigure(0, weight=1)

    left_scroll = ctk.CTkScrollableFrame(tab_work, fg_color="transparent")
    left_scroll.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=4)

    right_scroll = ctk.CTkScrollableFrame(tab_work, fg_color="transparent")
    right_scroll.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=4)

    def make_card(parent: Any, title: str, subtitle: str = "", border_color: Any = C_BORDER, fg_color: Any = C_CARD) -> Any:
        card = ctk.CTkFrame(
            parent,
            fg_color=fg_color,
            border_width=1,
            border_color=border_color,
            corner_radius=12,
        )
        card.pack(fill="x", pady=(0, 12))
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=14, pady=(12, 4))
        ctk.CTkLabel(head, text=title, font=(ui_font, 14, "bold"), text_color=C_TEXT, anchor="w").pack(side="left")
        if subtitle:
            sub = ctk.CTkLabel(head, text=subtitle, font=(ui_font, 11), text_color=C_MUTED, anchor="e")
            sub.pack(side="right")
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=14, pady=(2, 14))
        return body

    # --- 左侧卡片 1: 角色、服装与私密外貌词开关 ---
    role_body = make_card(left_scroll, "角色 · 服装 · 私密外貌词", "内置体型段严格隔离")

    var_char = ctk.StringVar(value="char-lan")
    var_outfit = ctk.StringVar(value="softgirl_sailor")
    var_custom_outfit = ctk.StringVar(value="")
    var_use_private = ctk.BooleanVar(value=True)

    grid_ro = ctk.CTkFrame(role_body, fg_color="transparent")
    grid_ro.pack(fill="x", pady=(2, 6))
    grid_ro.grid_columnconfigure(1, weight=1)

    ctk.CTkLabel(grid_ro, text="当前角色", font=(ui_font, 12, "bold"), text_color=C_TEXT).grid(row=0, column=0, sticky="w", pady=4, padx=(0, 10))
    opt_char = ctk.CTkOptionMenu(grid_ro, variable=var_char, values=["char-lan"], font=(ui_font, 12), dynamic_resizing=False)
    opt_char.grid(row=0, column=1, sticky="ew", pady=4)

    ctk.CTkLabel(grid_ro, text="服装预设", font=(ui_font, 12, "bold"), text_color=C_TEXT).grid(row=1, column=0, sticky="w", pady=4, padx=(0, 10))
    opt_outfit = ctk.CTkOptionMenu(grid_ro, variable=var_outfit, values=["softgirl_sailor"], font=(ui_font, 12), dynamic_resizing=False)
    opt_outfit.grid(row=1, column=1, sticky="ew", pady=4)

    ctk.CTkLabel(grid_ro, text="自定义服装", font=(ui_font, 12, "bold"), text_color=C_TEXT).grid(row=2, column=0, sticky="w", pady=4, padx=(0, 10))
    ent_custom_outfit = ctk.CTkEntry(grid_ro, textvariable=var_custom_outfit, placeholder_text="留空则使用上方服装预设", font=(mono_font, 11))
    ent_custom_outfit.grid(row=2, column=1, sticky="ew", pady=4)

    # 独立私密外貌词快捷状态条（让用户一眼找到并能立即开关/跳转编辑）
    priv_quick_box = ctk.CTkFrame(
        role_body,
        fg_color=C_PRIV_BG,
        border_width=1,
        border_color=C_PRIV_BORDER,
        corner_radius=10,
    )
    priv_quick_box.pack(fill="x", pady=(6, 6))

    priv_q_top = ctk.CTkFrame(priv_quick_box, fg_color="transparent")
    priv_q_top.pack(fill="x", padx=10, pady=(8, 2))
    sw_use_private = ctk.CTkSwitch(
        priv_q_top,
        text="启用「私密外貌词」拼入身份层",
        variable=var_use_private,
        font=(ui_font, 12, "bold"),
        text_color=C_TEXT,
    )
    sw_use_private.pack(side="left")

    btn_goto_private = ctk.CTkButton(
        priv_q_top,
        text="查看 / 编辑私密词 →",
        width=136,
        height=26,
        font=(ui_font, 11, "bold"),
        fg_color=C_PRIMARY_BTN,
        hover_color=C_PRIMARY_HOVER,
    )
    btn_goto_private.pack(side="right")

    lbl_priv_quick = ctk.CTkLabel(
        priv_quick_box,
        text="",
        font=(mono_font, 11),
        text_color=C_TEXT,
        justify="left",
        anchor="w",
    )
    lbl_priv_quick.pack(fill="x", padx=10, pady=(2, 8))
    bind_auto_wrap(lbl_priv_quick, min_wrap=320, padding=24)

    # 严格隔离提示条
    iso_box = ctk.CTkFrame(role_body, fg_color=C_WARN_BG, border_width=1, border_color=C_WARN_BORDER, corner_radius=8)
    iso_box.pack(fill="x", pady=(2, 6))
    lbl_iso_notice = ctk.CTkLabel(
        iso_box,
        text="🔒 四角色共用内置体型段已由系统底层严格隔离：本工具不读取、不打印、不增删、不拼接内置体型参数，正负向均禁止新增体型/骨架/年龄词。",
        font=(ui_font, 11),
        text_color=C_WARN_TEXT,
        justify="left",
        anchor="w",
    )
    lbl_iso_notice.pack(fill="x", padx=10, pady=6)
    bind_auto_wrap(lbl_iso_notice, min_wrap=320, padding=24)

    lbl_char_info = ctk.CTkLabel(
        role_body,
        text="",
        font=(mono_font, 11),
        text_color=C_MUTED,
        justify="left",
        anchor="w",
    )
    lbl_char_info.pack(fill="x", pady=(4, 0))
    bind_auto_wrap(lbl_char_info, min_wrap=320, padding=20)

    # --- 左侧卡片 2: 需求拆解与参考 Tag ---
    demand_body = make_card(left_scroll, "需求拆解与参考 Tag", "五维度灵活拆解 · 禁 upper body")

    ctk.CTkLabel(demand_body, text="自然语言动作 / 场景需求", font=(ui_font, 12, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", pady=(0, 4))
    txt_demand = ctk.CTkTextbox(demand_body, height=104, wrap="word", font=(ui_font, 12), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_demand.pack(fill="x", pady=(0, 8))
    txt_demand.insert(
        "1.0",
        "模仿草神坐姿：双腿向前张开、双膝抬起、脚在前方内侧靠拢、上半身微后靠、单手在身后床面撑住重心、头部微偏",
    )

    ctk.CTkLabel(
        demand_body,
        text="抓取到的参考 Tag（逗号分隔，自动清洗 upper body / 体型词 / 跨角色串词）",
        font=(ui_font, 12, "bold"),
        text_color=C_TEXT,
        anchor="w",
    ).pack(fill="x", pady=(0, 4))
    txt_scraped = ctk.CTkTextbox(demand_body, height=68, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_scraped.pack(fill="x", pady=(0, 8))
    txt_scraped.insert("1.0", "sitting on bed, spread legs")

    row_opts = ctk.CTkFrame(demand_body, fg_color="transparent")
    row_opts.pack(fill="x", pady=(2, 8))
    var_framing = ctk.StringVar(value="auto")
    var_count = ctk.StringVar(value="4")

    ctk.CTkLabel(row_opts, text="构图模式", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkOptionMenu(
        row_opts,
        variable=var_framing,
        values=["auto", "sitting", "waist", "closeup"],
        width=110,
        font=(mono_font, 11),
    ).pack(side="left", padx=(0, 16))

    ctk.CTkLabel(row_opts, text="候选组数", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkSegmentedButton(
        row_opts,
        values=["1", "2", "3", "4"],
        variable=var_count,
        width=140,
        font=(mono_font, 11),
    ).pack(side="left")

    row_action_btns = ctk.CTkFrame(demand_body, fg_color="transparent")
    row_action_btns.pack(fill="x", pady=(4, 0))
    row_action_btns.grid_columnconfigure(0, weight=1)
    row_action_btns.grid_columnconfigure(1, weight=1)

    btn_coach = ctk.CTkButton(
        row_action_btns,
        text="⚡ 五维度拆解生成候选",
        height=38,
        font=(ui_font, 13, "bold"),
        fg_color=C_PRIMARY_BTN,
        hover_color=C_PRIMARY_HOVER,
    )
    btn_coach.grid(row=0, column=0, sticky="ew", padx=(0, 6))

    btn_audit = ctk.CTkButton(
        row_action_btns,
        text="🛡️ 审查当前姿态层",
        height=38,
        font=(ui_font, 13, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_audit.grid(row=0, column=1, sticky="ew", padx=(6, 0))

    # --- 左侧卡片 3: 清洗提醒 & 命中的历史好动作 ---
    notes_body = make_card(left_scroll, "清洗提醒 & 命中的历史好动作", "防复发自动对照")
    txt_coach_notes = ctk.CTkTextbox(notes_body, height=185, wrap="word", font=(ui_font, 12), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_coach_notes.pack(fill="both", expand=True)
    txt_coach_notes.insert("1.0", "点击“五维度拆解生成候选”后，这里将完整显示：\n1) 被自动拦截/清洗的违规词与跨角色串词原因；\n2) 命中的 JSONL 历史好动作片段与使用说明。")
    txt_coach_notes.configure(state="disabled")

    # --- 右侧卡片 1: 动作候选与四层提示词组装 ---
    cand_body = make_card(right_scroll, "动作候选与四层提示词组装", "五维度结构化输出 · 全文展开")

    cand_state: Dict[str, Any] = {"result": None, "current_idx": 0}
    cand_seg_var = ctk.StringVar(value="候选 1")
    cand_label_map: Dict[str, int] = {"候选 1": 0, "候选 2": 1, "候选 3": 2, "候选 4": 3}

    def on_cand_seg_click(val: str) -> None:
        idx = cand_label_map.get(val, 0)
        show_candidate(idx)

    seg_cands = ctk.CTkSegmentedButton(
        cand_body,
        values=["候选 1", "候选 2", "候选 3", "候选 4"],
        variable=cand_seg_var,
        command=on_cand_seg_click,
        font=(ui_font, 12, "bold"),
        height=34,
    )
    seg_cands.pack(fill="x", pady=(0, 8))

    rationale_box = ctk.CTkFrame(cand_body, fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, corner_radius=8)
    rationale_box.pack(fill="x", pady=(0, 8))
    lbl_cand_rationale = ctk.CTkLabel(
        rationale_box,
        text="点击左侧“五维度拆解生成候选”即可生成多组差异化动作方案。",
        font=(ui_font, 12, "bold"),
        text_color=C_ACCENT,
        justify="left",
        anchor="w",
    )
    lbl_cand_rationale.pack(fill="x", padx=10, pady=8)
    bind_auto_wrap(lbl_cand_rationale, min_wrap=420, padding=28)

    ctk.CTkLabel(cand_body, text="五维度拆解与审计提示", font=(ui_font, 12, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", pady=(0, 4))
    txt_dims = ctk.CTkTextbox(cand_body, height=150, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_dims.pack(fill="x", pady=(0, 8))

    pose_head = ctk.CTkFrame(cand_body, fg_color="transparent")
    pose_head.pack(fill="x", pady=(0, 4))
    ctk.CTkLabel(
        pose_head,
        text="姿态与情绪层（可手动微调，出图前强制过铁律与错题审计）",
        font=(ui_font, 12, "bold"),
        text_color=C_TEXT,
    ).pack(side="left")
    btn_sync_preview = ctk.CTkButton(
        pose_head,
        text="刷新四层预览",
        width=110,
        height=24,
        font=(ui_font, 11),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_sync_preview.pack(side="right")

    txt_pose_edit = ctk.CTkTextbox(cand_body, height=90, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_pose_edit.pack(fill="x", pady=(0, 8))

    ctk.CTkLabel(
        cand_body,
        text="完整四层正向（含启用的私密外貌词） + 负向（含角色专属防串负向）只读预览",
        font=(ui_font, 12, "bold"),
        text_color=C_TEXT,
        anchor="w",
    ).pack(fill="x", pady=(0, 4))
    txt_full_preview = ctk.CTkTextbox(cand_body, height=185, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_full_preview.pack(fill="x")

    # --- 右侧卡片 2: ComfyUI 全链路出图 & PNG Chunk 双字段回读验证 ---
    exec_body = make_card(right_scroll, "ComfyUI 全链路出图 & PNG Chunk 双字段回读验证", "三 LoRA 串联 + Workflow 嵌入")

    var_server = ctk.StringVar(value="http://127.0.0.1:8188")
    var_seed = ctk.StringVar(value="")
    var_outdir = ctk.StringVar(value=str(core.DEFAULT_OUTPUT_DIR))
    var_prefix = ctk.StringVar(value="")

    grid_ex = ctk.CTkFrame(exec_body, fg_color="transparent")
    grid_ex.pack(fill="x", pady=(0, 6))
    grid_ex.grid_columnconfigure(1, weight=2)
    grid_ex.grid_columnconfigure(3, weight=1)
    grid_ex.grid_columnconfigure(5, weight=1)

    ctk.CTkLabel(grid_ex, text="ComfyUI 地址", font=(ui_font, 12), text_color=C_TEXT).grid(row=0, column=0, sticky="w", padx=(0, 6), pady=4)
    ctk.CTkEntry(grid_ex, textvariable=var_server, font=(mono_font, 11)).grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=4)

    ctk.CTkLabel(grid_ex, text="Seed (空=随机)", font=(ui_font, 12), text_color=C_TEXT).grid(row=0, column=2, sticky="w", padx=(0, 6), pady=4)
    ctk.CTkEntry(grid_ex, textvariable=var_seed, font=(mono_font, 11)).grid(row=0, column=3, sticky="ew", padx=(0, 12), pady=4)

    ctk.CTkLabel(grid_ex, text="文件前缀", font=(ui_font, 12), text_color=C_TEXT).grid(row=0, column=4, sticky="w", padx=(0, 6), pady=4)
    ctk.CTkEntry(grid_ex, textvariable=var_prefix, font=(mono_font, 11)).grid(row=0, column=5, sticky="ew", pady=4)

    row_dir = ctk.CTkFrame(exec_body, fg_color="transparent")
    row_dir.pack(fill="x", pady=(0, 8))
    ctk.CTkLabel(row_dir, text="输出目录", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 8))
    ctk.CTkEntry(row_dir, textvariable=var_outdir, font=(mono_font, 11)).pack(side="left", fill="x", expand=True, padx=(0, 8))

    def browse_outdir() -> None:
        chosen = filedialog.askdirectory(initialdir=var_outdir.get() or str(core.BASE_RUNTIME_DIR))
        if chosen:
            var_outdir.set(chosen)

    ctk.CTkButton(
        row_dir,
        text="浏览目录...",
        width=96,
        height=30,
        font=(ui_font, 12),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
        command=browse_outdir,
    ).pack(side="left")

    row_ex_btns = ctk.CTkFrame(exec_body, fg_color="transparent")
    row_ex_btns.pack(fill="x", pady=(0, 10))

    btn_generate = ctk.CTkButton(
        row_ex_btns,
        text="🚀 执行全链路出图 + PNG 回读验证",
        height=38,
        font=(ui_font, 13, "bold"),
        fg_color=C_SUCCESS_BTN,
        hover_color=C_SUCCESS_HOVER,
    )
    btn_generate.pack(side="left", padx=(0, 8))

    btn_dryrun = ctk.CTkButton(
        row_ex_btns,
        text="📄 Dry-Run 校验 Payload",
        height=38,
        font=(ui_font, 12, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_dryrun.pack(side="left", padx=(0, 8))

    btn_verify_png = ctk.CTkButton(
        row_ex_btns,
        text="🔍 回读校验本地 PNG...",
        height=38,
        font=(ui_font, 12, "bold"),
        fg_color=C_CARD_ALT,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
    )
    btn_verify_png.pack(side="left")

    exec_bottom = ctk.CTkFrame(exec_body, fg_color="transparent")
    exec_bottom.pack(fill="x")
    exec_bottom.grid_columnconfigure(0, weight=3)
    exec_bottom.grid_columnconfigure(1, weight=0)

    txt_exec_log = ctk.CTkTextbox(exec_bottom, height=240, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_exec_log.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

    preview_card = ctk.CTkFrame(exec_bottom, fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER, corner_radius=10, width=210, height=240)
    preview_card.grid(row=0, column=1, sticky="ns")
    preview_card.grid_propagate(False)

    lbl_img_preview = ctk.CTkLabel(
        preview_card,
        text="出图预览区\n(768×1024 按比例显示\n验证通过后渲染)",
        font=(ui_font, 11),
        text_color=C_MUTED,
        justify="center",
    )
    lbl_img_preview.pack(fill="both", expand=True, padx=6, pady=(6, 2))

    preview_holder: Dict[str, Any] = {"ctk_img": None, "last_path": None}

    def open_full_preview() -> None:
        p = preview_holder.get("last_path")
        if not p or not Path(p).exists() or not has_pil:
            return
        top = ctk.CTkToplevel(root)
        top.title(f"高清预览 · {Path(p).name}")
        top.geometry("620x840")
        im = Image.open(p)
        ratio = min(580 / im.width, 780 / im.height)
        nw, nh = max(1, int(im.width * ratio)), max(1, int(im.height * ratio))
        big_img = ctk.CTkImage(light_image=im, dark_image=im, size=(nw, nh))
        lbl = ctk.CTkLabel(top, image=big_img, text="")
        lbl.image = big_img  # type: ignore
        lbl.pack(fill="both", expand=True, padx=16, pady=16)

    btn_zoom_img = ctk.CTkButton(
        preview_card,
        text="放大查看原图",
        height=26,
        font=(ui_font, 11),
        fg_color=C_CARD,
        hover_color=C_BORDER,
        border_width=1,
        border_color=C_BORDER,
        text_color=C_TEXT,
        command=open_full_preview,
        state="disabled",
    )
    btn_zoom_img.pack(fill="x", padx=8, pady=(0, 8))

    def show_png_thumbnail(png_path_str: str) -> None:
        preview_holder["last_path"] = png_path_str
        if not has_pil:
            lbl_img_preview.configure(image=None, text=f"已验证 PNG:\n{Path(png_path_str).name}\n(安装 pillow 可显示缩略图)")
            return
        try:
            im = Image.open(png_path_str)
            max_w, max_h = 186, 194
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
            msg = f"当前角色 ({cid}) 暂无启用的私密外貌词。点击右侧按钮可查看或添加专属补充词。"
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
            _rep, fpos, fneg = controller.audit_pose(
                var_char.get(),
                var_outfit.get(),
                var_custom_outfit.get(),
                pose_now,
                use_private=bool(var_use_private.get()),
            )
            update_full_preview_box(fpos, fneg)
        except Exception:
            pass

    def on_character_changed(*_args: Any) -> None:
        cid = var_char.get()
        if cid not in controller.chars:
            return
        prof = controller.chars[cid]
        if prof.get("default_outfit") in controller.outfits and not var_custom_outfit.get().strip():
            var_outfit.set(prof["default_outfit"])
        src = prof.get("source", "builtin")
        lbl_char_info.configure(
            text=(
                f"角色: {prof.get('name')} ({cid}) | 来源: {src}\n"
                f"公开外貌层: {prof.get('identity_layer', '')}\n"
                f"专属防串负向: {prof.get('forbidden_tags', '')}"
            )
        )
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()

    def on_private_switch_toggle() -> None:
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()

    sw_use_private.configure(command=on_private_switch_toggle)
    btn_sync_preview.configure(command=sync_prompt_preview_from_pose)

    def refresh_char_dropdowns() -> None:
        char_keys = controller.list_character_keys()
        opt_char.configure(values=char_keys)
        if var_char.get() not in char_keys and char_keys:
            var_char.set(char_keys[0])
        outfit_keys = controller.list_outfit_keys()
        opt_outfit.configure(values=outfit_keys)
        if var_outfit.get() not in outfit_keys and outfit_keys:
            var_outfit.set(outfit_keys[0])
        on_character_changed()

    opt_char.configure(command=lambda _v: on_character_changed())
    opt_outfit.configure(command=lambda _v: sync_prompt_preview_from_pose())

    def show_candidate(idx: int) -> None:
        res = cand_state.get("result")
        if not res or not res.get("candidates"):
            return
        cands = res["candidates"]
        if idx < 0 or idx >= len(cands):
            idx = 0
        cand_state["current_idx"] = idx
        c = cands[idx]
        status_txt = "PASS" if c["audit_passed"] else "FAIL"
        lbl_cand_rationale.configure(text=f"【候选 {c['index']}: {c['title']} ({status_txt})】\n{c['rationale']}")

        txt_dims.configure(state="normal")
        txt_dims.delete("1.0", "end")
        for dim_name, tags in c["dimensions"].items():
            txt_dims.insert("end", f"{dim_name}: {', '.join(tags)}\n")
        if c["audit_issues"]:
            txt_dims.insert("end", "\n[审计提示]\n")
            for iss in c["audit_issues"]:
                txt_dims.insert("end", f"- [{iss['severity']}|{iss['rule_id']}] {iss['message']} -> {iss['suggestion']}\n")
        txt_dims.configure(state="disabled")

        txt_pose_edit.delete("1.0", "end")
        txt_pose_edit.insert("1.0", c["pose_layer"])
        update_full_preview_box(c["positive_prompt"], c["negative_prompt"])

    def on_coach_click() -> None:
        demand = txt_demand.get("1.0", "end").strip()
        if not demand:
            messagebox.showwarning("提示", "请先输入自然语言动作/场景需求。")
            return
        try:
            res = controller.generate_candidates(
                char_id=var_char.get(),
                outfit_id=var_outfit.get(),
                custom_outfit=var_custom_outfit.get(),
                demand=demand,
                scraped_tags=txt_scraped.get("1.0", "end").strip(),
                framing_mode=var_framing.get(),
                count=int(var_count.get()),
                use_private=bool(var_use_private.get()),
            )
        except Exception as exc:
            messagebox.showerror("拆解失败", str(exc))
            return

        cand_state["result"] = res
        txt_coach_notes.configure(state="normal")
        txt_coach_notes.delete("1.0", "end")
        if res["sanitize_notes"]:
            txt_coach_notes.insert("end", "[抓取 Tag 清洗与防串词拦截]\n")
            for n in res["sanitize_notes"]:
                txt_coach_notes.insert("end", f"• {n}\n")
            txt_coach_notes.insert("end", "\n")
        if res["matched_good_poses"]:
            txt_coach_notes.insert("end", "[命中的历史好动作片段参考]\n")
            for g in res["matched_good_poses"]:
                txt_coach_notes.insert(
                    "end",
                    f"• ({g['id']} | 角色:{g['character']} | {g['category']}) {', '.join(g['tags'])}\n  说明: {g['note']}\n",
                )
        if not res["sanitize_notes"] and not res["matched_good_poses"]:
            txt_coach_notes.insert("end", "无触发清洗拦截或额外提示。")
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
            messagebox.showwarning("提示", "姿态与情绪层为空，请先生成候选或输入姿态词。")
            return
        try:
            report, full_pos, full_neg = controller.audit_pose(
                var_char.get(),
                var_outfit.get(),
                var_custom_outfit.get(),
                pose_text,
                use_private=bool(var_use_private.get()),
            )
        except Exception as exc:
            messagebox.showerror("审计异常", str(exc))
            return
        update_full_preview_box(full_pos, full_neg)
        txt_exec_log.insert("end", report.format_text() + "\n\n")
        txt_exec_log.see("end")
        if not report.passed:
            messagebox.showerror("审计拦截", report.format_text())
        else:
            messagebox.showinfo("审计通过", report.format_text())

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
                outfit_id=var_outfit.get(),
                custom_outfit=var_custom_outfit.get(),
                pose_layer=pose_text,
                output_dir=Path(var_outdir.get()),
                seed=seed_val,
                prefix=var_prefix.get().strip() or None,
                dry_run=True,
                use_private=bool(var_use_private.get()),
            )
        except Exception as exc:
            messagebox.showerror("Dry-Run 失败", str(exc))
            return
        append_exec_log(f"[Dry-Run 成功] 角色={res['character']['name']} Seed={res['seed']}")
        append_exec_log(json.dumps(res["submission_payload"], ensure_ascii=False, indent=2)[:2400] + "\n...(完整 payload 已通过校验)")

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
            "outfit_id": var_outfit.get(),
            "custom_outfit": var_custom_outfit.get(),
            "pose_layer": pose_text,
            "output_dir": Path(var_outdir.get()),
            "seed": seed_val,
            "prefix": var_prefix.get().strip() or None,
            "use_private": bool(var_use_private.get()),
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
            info = controller.verify_png(Path(fpath))
        except Exception as exc:
            append_exec_log(f"[PNG 回读 FAIL] {fpath}: {exc}")
            messagebox.showerror("PNG 元数据校验失败", str(exc))
            return
        append_exec_log(f"[PNG 回读 PASS] {json.dumps(info, ensure_ascii=False)}")
        show_png_thumbnail(fpath)
        messagebox.showinfo("PNG 回读校验通过", json.dumps(info, ensure_ascii=False, indent=2))

    btn_dryrun.configure(command=on_dryrun_click)
    btn_generate.configure(command=on_generate_click)
    btn_verify_png.configure(command=on_verify_png_click)

    # ==================================================================
    # Tab 2: 错题与好动作记忆库 (JSONL 检索 + 全文详情展开 + 导入去重 + 录入)
    # ==================================================================
    tab_memory.grid_columnconfigure(0, weight=1)
    tab_memory.grid_rowconfigure(1, weight=1)

    mem_filter_card = ctk.CTkFrame(tab_memory, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    mem_filter_card.grid(row=0, column=0, sticky="ew", pady=(4, 8))

    mem_top = ctk.CTkFrame(mem_filter_card, fg_color="transparent")
    mem_top.pack(fill="x", padx=12, pady=10)

    var_mem_kind = ctk.StringVar(value="all")
    var_mem_char = ctk.StringVar(value="")
    var_mem_query = ctk.StringVar(value="")

    ctk.CTkLabel(mem_top, text="类型", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkOptionMenu(mem_top, variable=var_mem_kind, values=["all", "mistake", "good_pose"], width=118, font=(mono_font, 11)).pack(side="left", padx=(0, 12))

    ctk.CTkLabel(mem_top, text="角色过滤 (空=全部)", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkEntry(mem_top, textvariable=var_mem_char, width=130, placeholder_text="如 char-lan / *", font=(mono_font, 11)).pack(side="left", padx=(0, 12))

    ctk.CTkLabel(mem_top, text="关键词", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 6))
    ctk.CTkEntry(mem_top, textvariable=var_mem_query, width=200, placeholder_text="输入关键词过滤", font=(ui_font, 12)).pack(side="left", padx=(0, 10))

    btn_mem_refresh = ctk.CTkButton(mem_top, text="🔄 检索 / 刷新", width=110, font=(ui_font, 12, "bold"), fg_color=C_PRIMARY_BTN, hover_color=C_PRIMARY_HOVER)
    btn_mem_refresh.pack(side="left", padx=(0, 8))
    btn_mem_import = ctk.CTkButton(mem_top, text="📥 导入旧记忆文件 (.jsonl / .json)", width=210, font=(ui_font, 12, "bold"), fg_color=C_SUCCESS_BTN, hover_color=C_SUCCESS_HOVER)
    btn_mem_import.pack(side="right")

    # 中间区域：上表格 + 下完整详情查看区（彻底消除列宽截断看不全的问题）
    mem_mid = ctk.CTkFrame(tab_memory, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    mem_mid.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
    mem_mid.grid_columnconfigure(0, weight=1)
    mem_mid.grid_rowconfigure(0, weight=3)
    mem_mid.grid_rowconfigure(1, weight=2)

    tree_wrap = tk.Frame(mem_mid, bd=0, highlightthickness=0)
    tree_wrap.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 6))

    tree_style = ttk.Style()
    tree_style.theme_use("clam")

    def _sync_treeview_colors() -> None:
        is_dark = ctk.get_appearance_mode().lower() == "dark"
        bg = "#182338" if is_dark else "#FFFFFF"
        fg = "#F1F5F9" if is_dark else "#0F172A"
        hbg = "#26344D" if is_dark else "#E2E8F0"
        sel = "#0284C7" if is_dark else "#2563EB"
        tree_wrap.configure(bg=bg)
        tree_style.configure(
            "Coach.Treeview",
            background=bg,
            foreground=fg,
            fieldbackground=bg,
            borderwidth=0,
            rowheight=28,
            font=(ui_font, 10),
        )
        tree_style.configure(
            "Coach.Treeview.Heading",
            background=hbg,
            foreground=fg,
            relief="flat",
            font=(ui_font, 10, "bold"),
        )
        tree_style.map("Coach.Treeview", background=[("selected", sel)], foreground=[("selected", "#FFFFFF")])

    _sync_treeview_colors()

    mem_cols = ("id", "kind", "character", "category", "core", "note")
    tree_mem = ttk.Treeview(tree_wrap, columns=mem_cols, show="headings", style="Coach.Treeview")
    tree_mem.heading("id", text="ID")
    tree_mem.heading("kind", text="类型")
    tree_mem.heading("character", text="作用范围")
    tree_mem.heading("category", text="维度")
    tree_mem.heading("core", text="触发词 / 好动作标签")
    tree_mem.heading("note", text="修正方法 / 说明")
    tree_mem.column("id", width=65, anchor="center", stretch=False)
    tree_mem.column("kind", width=90, anchor="center", stretch=False)
    tree_mem.column("character", width=105, anchor="center", stretch=False)
    tree_mem.column("category", width=155, stretch=False)
    tree_mem.column("core", width=360)
    tree_mem.column("note", width=480)
    mem_vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree_mem.yview)
    tree_mem.configure(yscrollcommand=mem_vsb.set)
    tree_mem.pack(side="left", fill="both", expand=True)
    mem_vsb.pack(side="right", fill="y")

    mem_detail_frame = ctk.CTkFrame(mem_mid, fg_color="transparent")
    mem_detail_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
    ctk.CTkLabel(mem_detail_frame, text="选中条目完整详情（自动换行不截断）", font=(ui_font, 12, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", pady=(0, 4))
    txt_mem_detail = ctk.CTkTextbox(mem_detail_frame, height=110, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_mem_detail.pack(fill="both", expand=True)
    txt_mem_detail.insert("1.0", "点击上方列表任意一行，即可查看该错题或好动作的完整 JSON 记录与正反例。")
    txt_mem_detail.configure(state="disabled")

    displayed_mem_map: Dict[str, Dict[str, Any]] = {}

    def on_mem_select(_evt: Any = None) -> None:
        sel = tree_mem.selection()
        if not sel:
            return
        rec = displayed_mem_map.get(sel[0])
        if not rec:
            return
        txt_mem_detail.configure(state="normal")
        txt_mem_detail.delete("1.0", "end")
        txt_mem_detail.insert("1.0", json.dumps(rec, ensure_ascii=False, indent=2))
        txt_mem_detail.configure(state="disabled")

    tree_mem.bind("<<TreeviewSelect>>", on_mem_select)

    # 底部双录入卡片
    mem_forms = ctk.CTkFrame(tab_memory, fg_color="transparent")
    mem_forms.grid(row=2, column=0, sticky="ew", pady=(0, 4))
    mem_forms.grid_columnconfigure(0, weight=1)
    mem_forms.grid_columnconfigure(1, weight=1)

    card_m = ctk.CTkFrame(mem_forms, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    card_m.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
    ctk.CTkLabel(card_m, text="快速录入错题 (Mistake)", font=(ui_font, 13, "bold"), text_color=C_TEXT).pack(anchor="w", padx=12, pady=(10, 6))

    var_m_char = ctk.StringVar(value="*")
    var_m_cat = ctk.StringVar(value="limbs_spatial")
    var_m_triggers = ctk.StringVar(value="")
    var_m_companions = ctk.StringVar(value="")
    var_m_fix = ctk.StringVar(value="")
    var_m_reason = ctk.StringVar(value="")

    m_grid = ctk.CTkFrame(card_m, fg_color="transparent")
    m_grid.pack(fill="x", padx=12)
    m_grid.grid_columnconfigure(1, weight=1)
    for r_i, (label, var, ph) in enumerate([
        ("角色 (*=全局)", var_m_char, "* 或 char-lan"),
        ("触发词 (逗号)", var_m_triggers, "例如: spread legs"),
        ("伴随词 (可选)", var_m_companions, "缺任一词时报警"),
        ("修正方法", var_m_fix, "明确怎么改写才不会崩"),
        ("踩坑原因", var_m_reason, "说明之前为什么会画崩"),
    ]):
        ctk.CTkLabel(m_grid, text=label, font=(ui_font, 11), text_color=C_TEXT).grid(row=r_i, column=0, sticky="w", pady=2, padx=(0, 8))
        ctk.CTkEntry(m_grid, textvariable=var, placeholder_text=ph, font=(ui_font, 11), height=28).grid(row=r_i, column=1, sticky="ew", pady=2)
    ctk.CTkLabel(m_grid, text="维度分类", font=(ui_font, 11), text_color=C_TEXT).grid(row=5, column=0, sticky="w", pady=2, padx=(0, 8))
    ctk.CTkOptionMenu(
        m_grid,
        variable=var_m_cat,
        values=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere", "global"],
        font=(mono_font, 11),
        height=28,
    ).grid(row=5, column=1, sticky="ew", pady=2)
    btn_add_mistake = ctk.CTkButton(card_m, text="➕ 保存到错题本", height=32, font=(ui_font, 12, "bold"), fg_color=C_PRIMARY_BTN, hover_color=C_PRIMARY_HOVER)
    btn_add_mistake.pack(anchor="e", padx=12, pady=(8, 10))

    card_g = ctk.CTkFrame(mem_forms, fg_color=C_CARD, border_width=1, border_color=C_BORDER, corner_radius=12)
    card_g.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
    ctk.CTkLabel(card_g, text="快速录入好动作 (Good Pose)", font=(ui_font, 13, "bold"), text_color=C_TEXT).pack(anchor="w", padx=12, pady=(10, 6))

    var_g_char = ctk.StringVar(value="*")
    var_g_cat = ctk.StringVar(value="limbs_spatial")
    var_g_kw = ctk.StringVar(value="")
    var_g_tags = ctk.StringVar(value="")
    var_g_note = ctk.StringVar(value="")

    g_grid = ctk.CTkFrame(card_g, fg_color="transparent")
    g_grid.pack(fill="x", padx=12)
    g_grid.grid_columnconfigure(1, weight=1)
    for r_i, (label, var, ph) in enumerate([
        ("角色 (*=全局)", var_g_char, "* 或 char-yi"),
        ("检索词 (逗号)", var_g_kw, "如: 坐姿, 单手撑床"),
        ("动作标签 (逗号)", var_g_tags, "如: leaning back, one hand supporting"),
        ("适用说明", var_g_note, "适用场景与衔接注意事项"),
    ]):
        ctk.CTkLabel(g_grid, text=label, font=(ui_font, 11), text_color=C_TEXT).grid(row=r_i, column=0, sticky="w", pady=2, padx=(0, 8))
        ctk.CTkEntry(g_grid, textvariable=var, placeholder_text=ph, font=(ui_font, 11), height=28).grid(row=r_i, column=1, sticky="ew", pady=2)
    ctk.CTkLabel(g_grid, text="维度分类", font=(ui_font, 11), text_color=C_TEXT).grid(row=4, column=0, sticky="w", pady=2, padx=(0, 8))
    ctk.CTkOptionMenu(
        g_grid,
        variable=var_g_cat,
        values=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere"],
        font=(mono_font, 11),
        height=28,
    ).grid(row=4, column=1, sticky="ew", pady=2)
    btn_add_good = ctk.CTkButton(card_g, text="➕ 保存到好动作库", height=32, font=(ui_font, 12, "bold"), fg_color=C_SUCCESS_BTN, hover_color=C_SUCCESS_HOVER)
    btn_add_good.pack(anchor="e", padx=12, pady=(8, 10))

    def refresh_memory_table() -> None:
        for item in tree_mem.get_children():
            tree_mem.delete(item)
        displayed_mem_map.clear()
        kind_f = var_mem_kind.get()
        char_f = var_mem_char.get().strip().lower()
        q_f = var_mem_query.get().strip().lower()
        for r in controller.memory.records:
            if kind_f != "all" and r.get("kind") != kind_f:
                continue
            rc = str(r.get("character", "*")).strip().lower()
            if char_f and rc not in (char_f, "*"):
                continue
            blob = json.dumps(r, ensure_ascii=False).lower()
            if q_f and q_f not in blob:
                continue
            if r.get("kind") == "mistake":
                core_txt = ", ".join(r.get("triggers", []))
                note_txt = f"{r.get('fix', '')} | {r.get('reason', '')}"
            else:
                core_txt = ", ".join(r.get("tags", []))
                note_txt = f"[{','.join(r.get('keywords', []))}] {r.get('note', '')}"
            iid = tree_mem.insert(
                "",
                "end",
                values=(r.get("id", ""), r.get("kind", ""), r.get("character", "*"), r.get("category", ""), core_txt, note_txt),
            )
            displayed_mem_map[iid] = r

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
        refresh_memory_table()
        messagebox.showinfo("导入完成", f"新增 {added} 条记忆，跳过重复 {skipped} 条。\n已写入: {controller.memory.path}")

    def on_add_mistake() -> None:
        if not var_m_triggers.get().strip() or not var_m_fix.get().strip() or not var_m_reason.get().strip():
            messagebox.showwarning("字段缺失", "触发词、修正方法、踩坑原因均不能为空。")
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
        refresh_memory_table()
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
        refresh_memory_table()
        messagebox.showinfo("已保存", f"好动作 {saved['id']} 已写入 {controller.memory.path}")

    btn_mem_refresh.configure(command=refresh_memory_table)
    btn_mem_import.configure(command=on_import_memory)
    btn_add_mistake.configure(command=on_add_mistake)
    btn_add_good.configure(command=on_add_good)

    # ==================================================================
    # Tab 3: 多角色档案 + 独立「私密外貌词」管理区
    # ==================================================================
    chars_scroll = ctk.CTkScrollableFrame(tab_chars, fg_color="transparent")
    chars_scroll.pack(fill="both", expand=True)

    # --- 卡片 A: 独立「私密外貌词」管理区 ---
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
            "说明：此处管理您个人的私密补充外貌词（按角色或全局 * 存放，可随时查看、修改、开关启用）。\n"
            "与「系统内置体型段」完全分离：四角色共用内置体型段仍由底层严格隔离（不读取、不打印、不拼接），此处也禁止填写体型/骨架/年龄词。"
        ),
        font=(ui_font, 12),
        text_color=C_MUTED,
        justify="left",
        anchor="w",
    )
    priv_explain.pack(fill="x", pady=(0, 10))
    bind_auto_wrap(priv_explain, min_wrap=520, padding=32)

    var_priv_scope = ctk.StringVar(value="char-lan")
    var_priv_enabled = ctk.BooleanVar(value=True)
    var_priv_mask = ctk.BooleanVar(value=False)
    var_priv_note = ctk.StringVar(value="")

    priv_ctrl_row = ctk.CTkFrame(priv_mgr_body, fg_color="transparent")
    priv_ctrl_row.pack(fill="x", pady=(0, 8))

    ctk.CTkLabel(priv_ctrl_row, text="选择作用域:", font=(ui_font, 12, "bold"), text_color=C_TEXT).pack(side="left", padx=(0, 8))
    opt_priv_scope = ctk.CTkOptionMenu(
        priv_ctrl_row,
        variable=var_priv_scope,
        values=controller.list_private_scopes(),
        width=180,
        font=(mono_font, 12),
    )
    opt_priv_scope.pack(side="left", padx=(0, 18))

    sw_priv_enabled = ctk.CTkSwitch(
        priv_ctrl_row,
        text="启用该作用域私密外貌词",
        variable=var_priv_enabled,
        font=(ui_font, 12, "bold"),
        text_color=C_TEXT,
    )
    sw_priv_enabled.pack(side="left", padx=(0, 18))

    sw_priv_mask = ctk.CTkSwitch(
        priv_ctrl_row,
        text="防窥屏脱敏遮罩",
        variable=var_priv_mask,
        font=(ui_font, 12),
        text_color=C_MUTED,
    )
    sw_priv_mask.pack(side="left")

    ctk.CTkLabel(priv_mgr_body, text="私密外貌词标签（英文逗号分隔；留空表示暂不追加）:", font=(ui_font, 12, "bold"), text_color=C_TEXT, anchor="w").pack(fill="x", pady=(2, 4))
    txt_priv_tags = ctk.CTkTextbox(priv_mgr_body, height=96, wrap="word", font=(mono_font, 12), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_priv_tags.pack(fill="x", pady=(0, 8))

    priv_note_row = ctk.CTkFrame(priv_mgr_body, fg_color="transparent")
    priv_note_row.pack(fill="x", pady=(0, 8))
    ctk.CTkLabel(priv_note_row, text="备注:", font=(ui_font, 12), text_color=C_TEXT).pack(side="left", padx=(0, 8))
    ctk.CTkEntry(priv_note_row, textvariable=var_priv_note, font=(ui_font, 12), placeholder_text="记录该私密外貌词用途或注意事项").pack(side="left", fill="x", expand=True)

    priv_footer_row = ctk.CTkFrame(priv_mgr_body, fg_color="transparent")
    priv_footer_row.pack(fill="x", pady=(4, 0))

    lbl_priv_effective = ctk.CTkLabel(
        priv_footer_row,
        text="",
        font=(mono_font, 11),
        text_color=C_ACCENT,
        justify="left",
        anchor="w",
    )
    lbl_priv_effective.pack(side="left", fill="x", expand=True, padx=(0, 12))
    bind_auto_wrap(lbl_priv_effective, min_wrap=400, padding=24)

    btn_save_private = ctk.CTkButton(
        priv_footer_row,
        text="💾 保存并同步到工作台",
        height=36,
        width=190,
        font=(ui_font, 12, "bold"),
        fg_color=C_SUCCESS_BTN,
        hover_color=C_SUCCESS_HOVER,
    )
    btn_save_private.pack(side="right")

    priv_edit_cache: Dict[str, str] = {"raw_tags": ""}

    def load_private_scope_into_form(scope_key: str) -> None:
        entry = controller.get_private_entry(scope_key)
        var_priv_enabled.set(bool(entry.get("enabled", True)))
        var_priv_note.set(str(entry.get("note", "")))
        raw_tags = str(entry.get("tags", ""))
        priv_edit_cache["raw_tags"] = raw_tags

        txt_priv_tags.configure(state="normal")
        txt_priv_tags.delete("1.0", "end")
        if var_priv_mask.get() and raw_tags:
            masked = ", ".join(("*" * min(8, max(3, len(t)))) for t in core.split_tags(raw_tags))
            txt_priv_tags.insert("1.0", masked)
            txt_priv_tags.configure(state="disabled")
        else:
            txt_priv_tags.insert("1.0", raw_tags)

        target_cid = var_char.get() if scope_key == "*" else scope_key
        eff = controller.get_effective_private_tags(target_cid, use_private=True)
        if var_priv_mask.get() and eff:
            lbl_priv_effective.configure(text=f"[{target_cid}] 合并后私密词: (已开启防窥屏遮罩)")
        else:
            lbl_priv_effective.configure(text=f"[{target_cid}] 合并后生效私密词 (* + {target_cid}): {eff or '(空)'}")

    def on_priv_mask_toggle() -> None:
        if var_priv_mask.get():
            # 切到遮罩前先把刚输入的明文存到缓存
            priv_edit_cache["raw_tags"] = txt_priv_tags.get("1.0", "end").strip()
            txt_priv_tags.configure(state="normal")
            txt_priv_tags.delete("1.0", "end")
            raw = priv_edit_cache["raw_tags"]
            masked = ", ".join(("*" * min(8, max(3, len(t)))) for t in core.split_tags(raw)) if raw else ""
            txt_priv_tags.insert("1.0", masked)
            txt_priv_tags.configure(state="disabled")
        else:
            txt_priv_tags.configure(state="normal")
            txt_priv_tags.delete("1.0", "end")
            txt_priv_tags.insert("1.0", priv_edit_cache.get("raw_tags", ""))
        load_private_scope_into_form(var_priv_scope.get())

    def on_save_private() -> None:
        scope_k = var_priv_scope.get()
        if var_priv_mask.get():
            raw_tags = priv_edit_cache.get("raw_tags", "")
        else:
            raw_tags = txt_priv_tags.get("1.0", "end").strip()
            priv_edit_cache["raw_tags"] = raw_tags
        try:
            controller.save_private_entry(
                scope_key=scope_k,
                enabled=bool(var_priv_enabled.get()),
                tags=raw_tags,
                note=var_priv_note.get(),
            )
        except Exception as exc:
            messagebox.showerror("私密外貌词校验失败", str(exc))
            return
        load_private_scope_into_form(scope_k)
        refresh_private_quick_banner()
        sync_prompt_preview_from_pose()
        messagebox.showinfo("已保存", f"已保存 [{scope_k}] 私密外貌词到：\n{controller.private_path}")

    opt_priv_scope.configure(command=lambda v: load_private_scope_into_form(v))
    sw_priv_mask.configure(command=on_priv_mask_toggle)
    btn_save_private.configure(command=on_save_private)

    def goto_private_manager() -> None:
        tabview.set(TAB3_NAME)
        cid = var_char.get()
        if cid in controller.list_private_scopes():
            var_priv_scope.set(cid)
            load_private_scope_into_form(cid)

    btn_goto_private.configure(command=goto_private_manager)

    # --- 卡片 B: 四大正式角色档案与专属防串负向 ---
    chars_body = make_card(
        chars_scroll,
        "四大正式角色固定外貌与专属防串词负向",
        "支持导入页面 localStorage JSON 覆盖（自动忽略 bodyType）",
    )

    char_btn_row = ctk.CTkFrame(chars_body, fg_color="transparent")
    char_btn_row.pack(fill="x", pady=(0, 8))

    ctk.CTkLabel(
        char_btn_row,
        text="说明：char-yi（伊）保留 blunt bangs 防串词例外；其余跨角色专属特征均由审计引擎拦截。",
        font=(ui_font, 12),
        text_color=C_MUTED,
    ).pack(side="left")

    btn_load_ls = ctk.CTkButton(
        char_btn_row,
        text="📂 导入页面 localStorage JSON 覆盖",
        height=32,
        font=(ui_font, 12, "bold"),
        fg_color=C_PRIMARY_BTN,
        hover_color=C_PRIMARY_HOVER,
    )
    btn_load_ls.pack(side="right")

    txt_chars_view = ctk.CTkTextbox(chars_body, height=340, wrap="word", font=(mono_font, 11), fg_color=C_CARD_ALT, border_width=1, border_color=C_BORDER)
    txt_chars_view.pack(fill="both", expand=True)

    def refresh_chars_view() -> None:
        txt_chars_view.configure(state="normal")
        txt_chars_view.delete("1.0", "end")
        for cid, prof in controller.chars.items():
            txt_chars_view.insert(
                "end",
                f"=== {prof.get('name')} ({cid}) | 来源: {prof.get('source', 'builtin')} ===\n"
                f"  默认服装: {prof.get('default_outfit')}\n"
                f"  公开外貌层: {prof.get('identity_layer')}\n"
                f"  专属防串负向: {prof.get('forbidden_tags', '')}\n"
                f"  备注: {prof.get('notes', '')}\n\n",
            )
        txt_chars_view.configure(state="disabled")
        opt_priv_scope.configure(values=controller.list_private_scopes())

    def on_load_localstorage() -> None:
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
    refresh_memory_table()
    refresh_chars_view()
    load_private_scope_into_form(var_priv_scope.get())
    root.after(120, poll_queue)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(launch_desktop_app())
