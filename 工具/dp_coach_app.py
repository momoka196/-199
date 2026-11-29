#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dp_coach_app.py
===============
纯本地桌面客户端（Python 标准库 tkinter 原生窗口，无浏览器页面、无 Web 预览开销）。
直接复用 工具/flex_demand_coach.py 的核心引擎：
- 四大正式角色档案（char-lan / char-yi / char-mari / char-hoshino）及专属防串词负向
- 严格隔离四角色共用的内置体型段（不读取、不打印、不展示、不增删、不拼接）
- 五维度灵活动作拆解与多候选生成
- JSONL 错题与好动作记忆库（查看、检索、录入、从旧文件导入去重）
- 铁律审计（禁 upper body、禁新增体型/骨架/年龄词、跨角色防串词含 char-yi 的 blunt bangs 例外）
- ComfyUI 全链路出图（3 LoRA 串接 + extra_data.extra_pnginfo.workflow）+ 轮询 + 下载 + PNG chunk 双字段回读验证

运行方式：
    python 工具/dp_coach_app.py
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 确保从任意工作目录启动都能找到同目录下的 flex_demand_coach.py
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import flex_demand_coach as core  # noqa: E402


# ==============================================================================
# 1. 无头逻辑控制器（解耦 tkinter，便于单元测试与线程安全调用）
# ==============================================================================

class CoachAppController:
    """封装记忆库、多角色档案、五维度拆解、审计与 ComfyUI 全链路执行逻辑。"""

    def __init__(
        self,
        memory_path: Path = core.DEFAULT_MEMORY_PATH,
        profiles_path: Path = core.DEFAULT_PROFILES_PATH,
        localstorage_path: Optional[str] = None,
    ):
        self.memory_path = Path(memory_path)
        self.profiles_path = Path(profiles_path)
        self.localstorage_path = localstorage_path
        self.memory = core.MemoryBank(self.memory_path)
        self.chars, self.outfits = core.load_merged_profiles(self.profiles_path, self.localstorage_path)

    def reload_all(self, localstorage_path: Optional[str] = None) -> None:
        if localstorage_path is not None:
            self.localstorage_path = localstorage_path
        self.memory.load()
        self.chars, self.outfits = core.load_merged_profiles(self.profiles_path, self.localstorage_path)

    def get_locked_summary(self) -> str:
        l1, l2, l3 = core.FIXED_LORAS
        return (
            f"UNET: {core.FIXED_MODELS['unet_name']} | "
            f"CLIP: {core.FIXED_MODELS['clip_name']} ({core.FIXED_MODELS['clip_type']}) | "
            f"VAE: {core.FIXED_MODELS['vae_name']} | "
            f"LoRA: {l1['lora_name']}({l1['strength_model']:.2f}/{l1['strength_clip']:.2f}) -> "
            f"{l2['lora_name']}({l2['strength_model']:.2f}/{l2['strength_clip']:.2f}) -> "
            f"{l3['lora_name']}({l3['strength_model']:.2f}/{l3['strength_clip']:.2f}) | "
            f"KSampler: {core.FIXED_SAMPLER['steps']}步 / CFG {core.FIXED_SAMPLER['cfg']} / "
            f"{core.FIXED_SAMPLER['sampler_name']} / {core.FIXED_SAMPLER['scheduler']} | "
            f"{core.FIXED_LATENT['width']}×{core.FIXED_LATENT['height']} | 禁 upper body & 体型词"
        )

    def list_character_keys(self) -> List[str]:
        return list(self.chars.keys())

    def list_outfit_keys(self) -> List[str]:
        return list(self.outfits.keys())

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
    ) -> Dict[str, Any]:
        prof, oid, olayer = self.resolve_char_and_outfit(char_id, outfit_id, custom_outfit)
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
        )

    def audit_pose(
        self,
        char_id: str,
        outfit_id: Optional[str],
        custom_outfit: str,
        pose_layer: str,
        extra_neg: str = "",
    ) -> Tuple[core.AuditReport, str, str]:
        prof, _oid, olayer = self.resolve_char_and_outfit(char_id, outfit_id, custom_outfit)
        report = core.audit_pose_and_extras(
            pose_prompt=pose_layer,
            memory=self.memory,
            char_profile=prof,
            all_chars=self.chars,
            outfit_layer=olayer,
            extra_negative=extra_neg,
        )
        full_pos, full_neg = core.assemble_full_prompt(
            identity_layer=prof["identity_layer"],
            outfit_layer=olayer,
            pose_layer=pose_layer,
            forbidden_tags=str(prof.get("forbidden_tags", "")),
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
    ) -> Dict[str, Any]:
        prof, oid, olayer = self.resolve_char_and_outfit(char_id, outfit_id, custom_outfit)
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
        )

    def import_memory_file(self, src_path: Path) -> Tuple[int, int]:
        return self.memory.import_from_file(src_path)

    def verify_png(self, png_path: Path) -> Dict[str, Any]:
        return core.verify_png_metadata(png_path)


# ==============================================================================
# 2. 原生 Tkinter 桌面窗口界面
# ==============================================================================

def launch_desktop_app() -> int:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError as exc:
        print(
            f"[ERROR] 当前 Python 环境缺少 tkinter 模块 ({exc})。\n"
            "请在带 tkinter 的桌面 Python 环境（Windows 官方 Python 默认自带）运行，\n"
            "或直接使用纯命令行工具: python 工具/flex_demand_coach.py --help",
            file=sys.stderr,
        )
        return 1

    controller = CoachAppController()

    root = tk.Tk()
    root.title("DP Coach · 本地动作拆解 / 错题防复发 / ComfyUI 全链路验证桌面端")
    root.geometry("1380x880")
    root.minsize(1160, 760)

    style = ttk.Style(root)
    for theme_name in ("vista", "clam", "alt", "default"):
        if theme_name in style.theme_names():
            style.theme_use(theme_name)
            break

    bg_queue: queue.Queue[Tuple[str, Any]] = queue.Queue()

    # ------------------------------------------------------------------
    # 顶部：锁定铁律摘要条（只读）
    # ------------------------------------------------------------------
    top_bar = ttk.Frame(root, padding=(10, 6))
    top_bar.pack(fill="x")
    ttk.Label(
        top_bar,
        text="🔒 锁定铁律配置:",
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side="left")
    ttk.Label(
        top_bar,
        text=controller.get_locked_summary(),
        foreground="#1b4d3e",
        font=("Consolas", 9),
    ).pack(side="left", padx=(6, 0))

    # 主标签页容器
    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    tab_work = ttk.Frame(notebook, padding=8)
    tab_memory = ttk.Frame(notebook, padding=8)
    tab_chars = ttk.Frame(notebook, padding=8)
    notebook.add(tab_work, text=" 1. 需求拆解与全链路出图 ")
    notebook.add(tab_memory, text=" 2. 错题与好动作记忆库 (JSONL) ")
    notebook.add(tab_chars, text=" 3. 多角色与防串词配置 ")

    # ==================================================================
    # Tab 1: 工作台（左：参数与需求；右：候选拆解、提示词预览与出图验证）
    # ==================================================================
    paned = ttk.PanedWindow(tab_work, orient="horizontal")
    paned.pack(fill="both", expand=True)

    left_pane = ttk.Frame(paned, padding=(0, 0, 8, 0))
    right_pane = ttk.Frame(paned, padding=(8, 0, 0, 0))
    paned.add(left_pane, weight=4)
    paned.add(right_pane, weight=6)

    # --- 左侧：角色、服装、需求与抓取 Tag ---
    lf_role = ttk.LabelFrame(left_pane, text="角色与服装（严格隔离内置体型段）", padding=8)
    lf_role.pack(fill="x", pady=(0, 8))

    var_char = tk.StringVar(value="char-lan")
    var_outfit = tk.StringVar(value="softgirl_sailor")
    var_custom_outfit = tk.StringVar(value="")

    row_c = ttk.Frame(lf_role)
    row_c.pack(fill="x", pady=2)
    ttk.Label(row_c, text="当前角色:", width=10).pack(side="left")
    cmb_char = ttk.Combobox(row_c, textvariable=var_char, state="readonly", width=26)
    cmb_char.pack(side="left", padx=(0, 6))

    row_o = ttk.Frame(lf_role)
    row_o.pack(fill="x", pady=2)
    ttk.Label(row_o, text="服装预设:", width=10).pack(side="left")
    cmb_outfit = ttk.Combobox(row_o, textvariable=var_outfit, state="readonly", width=26)
    cmb_outfit.pack(side="left")

    row_co = ttk.Frame(lf_role)
    row_co.pack(fill="x", pady=2)
    ttk.Label(row_co, text="自定义服装:", width=10).pack(side="left")
    ttk.Entry(row_co, textvariable=var_custom_outfit).pack(side="left", fill="x", expand=True)

    lbl_char_info = ttk.Label(lf_role, text="", wraplength=420, foreground="#333333", justify="left")
    lbl_char_info.pack(fill="x", pady=(6, 0))

    lf_demand = ttk.LabelFrame(left_pane, text="需求拆解与参考 Tag", padding=8)
    lf_demand.pack(fill="both", expand=True, pady=(0, 8))

    ttk.Label(lf_demand, text="自然语言动作/场景需求:").pack(anchor="w")
    txt_demand = scrolledtext.ScrolledText(lf_demand, height=5, wrap="word", font=("Microsoft YaHei UI", 9))
    txt_demand.pack(fill="x", pady=(2, 6))
    txt_demand.insert(
        "1.0",
        "模仿草神坐姿：双腿向前张开、双膝抬起、脚在前方内侧靠拢、上半身微后靠、单手在身后床面撑住重心、头部微偏",
    )

    ttk.Label(lf_demand, text="抓取到的参考 Tag（逗号分隔，将自动清洗 upper body / 体型词 / 跨角色串词）:").pack(anchor="w")
    txt_scraped = scrolledtext.ScrolledText(lf_demand, height=3, wrap="word", font=("Consolas", 9))
    txt_scraped.pack(fill="x", pady=(2, 6))
    txt_scraped.insert("1.0", "sitting on bed, spread legs")

    row_opt = ttk.Frame(lf_demand)
    row_opt.pack(fill="x", pady=2)
    var_framing = tk.StringVar(value="auto")
    var_count = tk.IntVar(value=4)
    ttk.Label(row_opt, text="构图模式:").pack(side="left")
    ttk.Combobox(
        row_opt,
        textvariable=var_framing,
        values=["auto", "sitting", "waist", "closeup"],
        state="readonly",
        width=10,
    ).pack(side="left", padx=(4, 12))
    ttk.Label(row_opt, text="候选组数:").pack(side="left")
    ttk.Spinbox(row_opt, from_=1, to=4, textvariable=var_count, width=4).pack(side="left", padx=4)

    row_btn_coach = ttk.Frame(lf_demand)
    row_btn_coach.pack(fill="x", pady=(8, 2))
    btn_coach = ttk.Button(row_btn_coach, text="⚡ 五维度拆解生成候选")
    btn_coach.pack(side="left", fill="x", expand=True, padx=(0, 4))
    btn_audit = ttk.Button(row_btn_coach, text="🛡️ 审查当前姿态层")
    btn_audit.pack(side="left", fill="x", expand=True, padx=(4, 0))

    lf_notes = ttk.LabelFrame(left_pane, text="清洗提醒 & 命中的历史好动作", padding=8)
    lf_notes.pack(fill="both", expand=True)
    txt_coach_notes = scrolledtext.ScrolledText(lf_notes, height=8, wrap="word", font=("Microsoft YaHei UI", 9))
    txt_coach_notes.pack(fill="both", expand=True)

    # --- 右侧：候选切换 + 五维度拆解 + 提示词预览 + ComfyUI 出图与 PNG 回读 ---
    lf_cand = ttk.LabelFrame(right_pane, text="动作候选与四层提示词组装", padding=8)
    lf_cand.pack(fill="both", expand=True, pady=(0, 8))

    cand_btn_bar = ttk.Frame(lf_cand)
    cand_btn_bar.pack(fill="x", pady=(0, 6))
    var_cand_idx = tk.IntVar(value=0)
    cand_state: Dict[str, Any] = {"result": None}

    lbl_cand_rationale = ttk.Label(lf_cand, text="点击左侧“五维度拆解生成候选”即可生成多组差异化动作。", wraplength=740, foreground="#0b5394")
    lbl_cand_rationale.pack(fill="x", pady=(0, 4))

    txt_dims = scrolledtext.ScrolledText(lf_cand, height=6, wrap="word", font=("Consolas", 9))
    txt_dims.pack(fill="x", pady=(0, 6))

    ttk.Label(lf_cand, text="姿态与情绪层（可手动微调，出图前强制过铁律与错题审计）:").pack(anchor="w")
    txt_pose_edit = scrolledtext.ScrolledText(lf_cand, height=4, wrap="word", font=("Consolas", 9))
    txt_pose_edit.pack(fill="x", pady=(2, 6))

    ttk.Label(lf_cand, text="完整四层正向 + 负向（含角色专属防串负向）只读预览:").pack(anchor="w")
    txt_full_preview = scrolledtext.ScrolledText(lf_cand, height=7, wrap="word", font=("Consolas", 9))
    txt_full_preview.pack(fill="both", expand=True)

    # --- ComfyUI 执行与 PNG 元数据回读区 ---
    lf_exec = ttk.LabelFrame(right_pane, text="ComfyUI 全链路出图 & PNG Chunk 双字段回读验证", padding=8)
    lf_exec.pack(fill="x")

    var_server = tk.StringVar(value="http://127.0.0.1:8188")
    var_seed = tk.StringVar(value="")
    var_outdir = tk.StringVar(value=str((SCRIPT_DIR.parent / "outputs").resolve()))
    var_prefix = tk.StringVar(value="")

    row_e1 = ttk.Frame(lf_exec)
    row_e1.pack(fill="x", pady=2)
    ttk.Label(row_e1, text="ComfyUI 地址:").pack(side="left")
    ttk.Entry(row_e1, textvariable=var_server, width=26).pack(side="left", padx=(4, 10))
    ttk.Label(row_e1, text="Seed (空=随机):").pack(side="left")
    ttk.Entry(row_e1, textvariable=var_seed, width=14).pack(side="left", padx=(4, 10))
    ttk.Label(row_e1, text="前缀:").pack(side="left")
    ttk.Entry(row_e1, textvariable=var_prefix, width=16).pack(side="left", padx=4)

    row_e2 = ttk.Frame(lf_exec)
    row_e2.pack(fill="x", pady=2)
    ttk.Label(row_e2, text="输出目录:").pack(side="left")
    ttk.Entry(row_e2, textvariable=var_outdir).pack(side="left", fill="x", expand=True, padx=4)

    def browse_outdir() -> None:
        chosen = filedialog.askdirectory(initialdir=var_outdir.get() or str(SCRIPT_DIR))
        if chosen:
            var_outdir.set(chosen)

    ttk.Button(row_e2, text="浏览...", command=browse_outdir).pack(side="left")

    row_e3 = ttk.Frame(lf_exec)
    row_e3.pack(fill="x", pady=(6, 4))
    btn_generate = ttk.Button(row_e3, text="🚀 执行全链路出图 + PNG 回读验证")
    btn_generate.pack(side="left", padx=(0, 6))
    btn_dryrun = ttk.Button(row_e3, text="📄 仅生成完整 API+Workflow (Dry-Run)")
    btn_dryrun.pack(side="left", padx=(0, 6))
    btn_verify_png = ttk.Button(row_e3, text="🔍 回读校验本地 PNG...")
    btn_verify_png.pack(side="left")

    exec_bottom = ttk.Frame(lf_exec)
    exec_bottom.pack(fill="x", pady=(4, 0))
    txt_exec_log = scrolledtext.ScrolledText(exec_bottom, height=7, wrap="word", font=("Consolas", 9))
    txt_exec_log.pack(side="left", fill="both", expand=True)

    lbl_img_preview = ttk.Label(exec_bottom, text="出图预览区\n(验证通过后显示)", width=24, anchor="center", relief="groove")
    lbl_img_preview.pack(side="left", fill="y", padx=(8, 0))
    preview_holder: Dict[str, Any] = {"photo": None}

    # ------------------------------------------------------------------
    # Tab 1 逻辑绑定
    # ------------------------------------------------------------------
    def refresh_char_dropdowns() -> None:
        char_keys = controller.list_character_keys()
        cmb_char["values"] = char_keys
        if var_char.get() not in char_keys and char_keys:
            var_char.set(char_keys[0])
        outfit_keys = controller.list_outfit_keys()
        cmb_outfit["values"] = outfit_keys
        if var_outfit.get() not in outfit_keys and outfit_keys:
            var_outfit.set(outfit_keys[0])
        on_character_changed()

    def update_full_preview_box(full_pos: str, full_neg: str) -> None:
        txt_full_preview.configure(state="normal")
        txt_full_preview.delete("1.0", "end")
        txt_full_preview.insert(
            "1.0",
            f"[正向 4 层]\n{full_pos}\n\n[负向（含当前角色专属 forbiddenTags）]\n{full_neg}\n",
        )
        txt_full_preview.configure(state="disabled")

    def on_character_changed(_event: Any = None) -> None:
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
                f"外貌层: {prof.get('identity_layer', '')}\n"
                f"专属防串负向: {prof.get('forbidden_tags', '')}"
            )
        )
        pose_now = txt_pose_edit.get("1.0", "end").strip()
        if pose_now:
            try:
                _rep, fpos, fneg = controller.audit_pose(
                    cid, var_outfit.get(), var_custom_outfit.get(), pose_now
                )
                update_full_preview_box(fpos, fneg)
            except Exception:
                pass

    cmb_char.bind("<<ComboboxSelected>>", on_character_changed)
    cmb_outfit.bind("<<ComboboxSelected>>", on_character_changed)

    def show_candidate(idx: int) -> None:
        res = cand_state.get("result")
        if not res or not res.get("candidates"):
            return
        cands = res["candidates"]
        if idx < 0 or idx >= len(cands):
            idx = 0
        var_cand_idx.set(idx)
        c = cands[idx]
        status_txt = "PASS" if c["audit_passed"] else "FAIL"
        lbl_cand_rationale.configure(text=f"【候选 {c['index']}: {c['title']} ({status_txt})】 {c['rationale']}")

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

    cand_radios: List[ttk.Radiobutton] = []
    for i in range(4):
        rb = ttk.Radiobutton(
            cand_btn_bar,
            text=f"候选 {i + 1}",
            value=i,
            variable=var_cand_idx,
            command=lambda k=i: show_candidate(k),
        )
        rb.pack(side="left", padx=(0, 8))
        cand_radios.append(rb)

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
                    f"• ({g['id']}|角色:{g['character']}|{g['category']}) {', '.join(g['tags'])}\n  说明: {g['note']}\n",
                )
        if not res["sanitize_notes"] and not res["matched_good_poses"]:
            txt_coach_notes.insert("end", "无触发清洗拦截或额外提示。")
        txt_coach_notes.configure(state="disabled")

        for i, rb in enumerate(cand_radios):
            if i < len(res["candidates"]):
                rb.configure(state="normal", text=f"候选 {i + 1}: {res['candidates'][i]['title'][:10]}")
            else:
                rb.configure(state="disabled", text=f"候选 {i + 1}")
        show_candidate(0)

    def on_audit_click() -> None:
        pose_text = txt_pose_edit.get("1.0", "end").strip()
        if not pose_text:
            messagebox.showwarning("提示", "姿态与情绪层为空，请先生成候选或输入姿态词。")
            return
        try:
            report, full_pos, full_neg = controller.audit_pose(
                var_char.get(), var_outfit.get(), var_custom_outfit.get(), pose_text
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
            )
        except Exception as exc:
            messagebox.showerror("Dry-Run 失败", str(exc))
            return
        append_exec_log(f"[Dry-Run 成功] 角色={res['character']['name']} Seed={res['seed']}")
        append_exec_log(json.dumps(res["submission_payload"], ensure_ascii=False, indent=2)[:1800] + "\n...(完整 payload 已通过校验)")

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
            initialdir=var_outdir.get() or str(SCRIPT_DIR),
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
        try:
            img = tk.PhotoImage(file=fpath)
            preview_holder["photo"] = img.subsample(4, 4)
            lbl_img_preview.configure(image=preview_holder["photo"], text="")
        except Exception:
            pass
        messagebox.showinfo("PNG 回读校验通过", json.dumps(info, ensure_ascii=False, indent=2))

    btn_dryrun.configure(command=on_dryrun_click)
    btn_generate.configure(command=on_generate_click)
    btn_verify_png.configure(command=on_verify_png_click)

    # ==================================================================
    # Tab 2: 错题与好动作记忆库 (JSONL 查看、检索、录入、导入)
    # ==================================================================
    mem_top = ttk.Frame(tab_memory, padding=(0, 0, 0, 6))
    mem_top.pack(fill="x")

    var_mem_kind = tk.StringVar(value="all")
    var_mem_char = tk.StringVar(value="")
    var_mem_query = tk.StringVar(value="")

    ttk.Label(mem_top, text="类型:").pack(side="left")
    ttk.Combobox(mem_top, textvariable=var_mem_kind, values=["all", "mistake", "good_pose"], state="readonly", width=11).pack(side="left", padx=(4, 10))
    ttk.Label(mem_top, text="角色过滤(空=全部):").pack(side="left")
    ttk.Entry(mem_top, textvariable=var_mem_char, width=14).pack(side="left", padx=(4, 10))
    ttk.Label(mem_top, text="关键词:").pack(side="left")
    ttk.Entry(mem_top, textvariable=var_mem_query, width=22).pack(side="left", padx=(4, 8))

    btn_mem_refresh = ttk.Button(mem_top, text="🔄 检索/刷新")
    btn_mem_refresh.pack(side="left", padx=(0, 6))
    btn_mem_import = ttk.Button(mem_top, text="📥 导入旧记忆文件 (.jsonl / .json)")
    btn_mem_import.pack(side="left")

    mem_cols = ("id", "kind", "character", "category", "core", "note")
    tree_mem = ttk.Treeview(tab_memory, columns=mem_cols, show="headings", height=12)
    tree_mem.heading("id", text="ID")
    tree_mem.heading("kind", text="类型")
    tree_mem.heading("character", text="作用范围")
    tree_mem.heading("category", text="维度")
    tree_mem.heading("core", text="触发词 / 好动作标签")
    tree_mem.heading("note", text="修正方法 / 说明")
    tree_mem.column("id", width=65, anchor="center")
    tree_mem.column("kind", width=85, anchor="center")
    tree_mem.column("character", width=95, anchor="center")
    tree_mem.column("category", width=145)
    tree_mem.column("core", width=360)
    tree_mem.column("note", width=480)
    tree_mem.pack(fill="both", expand=True, pady=(0, 8))

    mem_forms = ttk.Frame(tab_memory)
    mem_forms.pack(fill="x")

    # 左表单：录入错题
    lf_add_m = ttk.LabelFrame(mem_forms, text="快速录入错题 (Mistake)", padding=8)
    lf_add_m.pack(side="left", fill="both", expand=True, padx=(0, 6))
    var_m_char = tk.StringVar(value="*")
    var_m_cat = tk.StringVar(value="limbs_spatial")
    var_m_triggers = tk.StringVar(value="")
    var_m_companions = tk.StringVar(value="")
    var_m_fix = tk.StringVar(value="")
    var_m_reason = tk.StringVar(value="")

    for label, var, w in [
        ("角色(*=全局):", var_m_char, 24),
        ("触发词(逗号):", var_m_triggers, 40),
        ("伴随词(可选):", var_m_companions, 40),
        ("修正方法:", var_m_fix, 40),
        ("踩坑原因:", var_m_reason, 40),
    ]:
        r = ttk.Frame(lf_add_m)
        r.pack(fill="x", pady=1)
        ttk.Label(r, text=label, width=14).pack(side="left")
        ttk.Entry(r, textvariable=var, width=w).pack(side="left", fill="x", expand=True)

    r_mc = ttk.Frame(lf_add_m)
    r_mc.pack(fill="x", pady=1)
    ttk.Label(r_mc, text="维度分类:", width=14).pack(side="left")
    ttk.Combobox(
        r_mc,
        textvariable=var_m_cat,
        values=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere", "global"],
        state="readonly",
    ).pack(side="left", fill="x", expand=True)
    btn_add_mistake = ttk.Button(lf_add_m, text="➕ 保存到错题本")
    btn_add_mistake.pack(anchor="e", pady=(6, 0))

    # 右表单：录入好动作
    lf_add_g = ttk.LabelFrame(mem_forms, text="快速录入好动作 (Good Pose)", padding=8)
    lf_add_g.pack(side="left", fill="both", expand=True, padx=(6, 0))
    var_g_char = tk.StringVar(value="*")
    var_g_cat = tk.StringVar(value="limbs_spatial")
    var_g_kw = tk.StringVar(value="")
    var_g_tags = tk.StringVar(value="")
    var_g_note = tk.StringVar(value="")

    for label, var, w in [
        ("角色(*=全局):", var_g_char, 24),
        ("检索词(逗号):", var_g_kw, 40),
        ("动作标签(逗号):", var_g_tags, 40),
        ("适用说明:", var_g_note, 40),
    ]:
        r = ttk.Frame(lf_add_g)
        r.pack(fill="x", pady=1)
        ttk.Label(r, text=label, width=14).pack(side="left")
        ttk.Entry(r, textvariable=var, width=w).pack(side="left", fill="x", expand=True)

    r_gc = ttk.Frame(lf_add_g)
    r_gc.pack(fill="x", pady=1)
    ttk.Label(r_gc, text="维度分类:", width=14).pack(side="left")
    ttk.Combobox(
        r_gc,
        textvariable=var_g_cat,
        values=["framing_and_posture", "torso_and_support", "head_and_gaze", "limbs_spatial", "lighting_and_atmosphere"],
        state="readonly",
    ).pack(side="left", fill="x", expand=True)
    btn_add_good = ttk.Button(lf_add_g, text="➕ 保存到好动作库")
    btn_add_good.pack(anchor="e", pady=(6, 0))

    def refresh_memory_table() -> None:
        for item in tree_mem.get_children():
            tree_mem.delete(item)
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
            tree_mem.insert(
                "",
                "end",
                values=(r.get("id", ""), r.get("kind", ""), r.get("character", "*"), r.get("category", ""), core_txt, note_txt),
            )

    def on_import_memory() -> None:
        fpath = filedialog.askopenfilename(
            title="选择以前记录的错题/好动作文件",
            initialdir=str(SCRIPT_DIR),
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
    # Tab 3: 多角色与防串词配置（含页面 localStorage JSON 导入覆盖）
    # ==================================================================
    char_top = ttk.Frame(tab_chars, padding=(0, 0, 0, 6))
    char_top.pack(fill="x")
    ttk.Label(
        char_top,
        text="四角色固定外貌与专属防串负向（严禁出现内置体型段；可导入页面导出的 studio_localstorage.json 覆盖）:",
    ).pack(side="left")
    btn_load_ls = ttk.Button(char_top, text="📂 导入页面 localStorage JSON 覆盖")
    btn_load_ls.pack(side="right")

    txt_chars_view = scrolledtext.ScrolledText(tab_chars, wrap="word", font=("Consolas", 9))
    txt_chars_view.pack(fill="both", expand=True)

    def refresh_chars_view() -> None:
        txt_chars_view.configure(state="normal")
        txt_chars_view.delete("1.0", "end")
        for cid, prof in controller.chars.items():
            txt_chars_view.insert(
                "end",
                f"=== {prof.get('name')} ({cid}) | 来源: {prof.get('source', 'builtin')} ===\n"
                f"  默认服装: {prof.get('default_outfit')}\n"
                f"  外貌层: {prof.get('identity_layer')}\n"
                f"  专属防串负向: {prof.get('forbidden_tags', '')}\n"
                f"  备注: {prof.get('notes', '')}\n\n",
            )
        txt_chars_view.configure(state="disabled")

    def on_load_localstorage() -> None:
        fpath = filedialog.askopenfilename(
            title="选择从页面 localStorage 导出的 JSON 配置文件",
            initialdir=str(SCRIPT_DIR),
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
        messagebox.showinfo("已应用覆盖", f"已按页面实际配置加载角色档案：{fpath}")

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
                        append_exec_log(f"  ✓ 已回读校验: {v['file']} | chunks={v['chunk_keys']} | nodes={v['workflow_node_count']}")
                        try:
                            img = tk.PhotoImage(file=v["file"])
                            preview_holder["photo"] = img.subsample(4, 4)
                            lbl_img_preview.configure(image=preview_holder["photo"], text="")
                        except Exception:
                            pass
                    messagebox.showinfo("出图与元数据校验完成", f"成功生成并验证 {len(res['verified_images'])} 张 PNG（prompt + workflow 双字段均通过）！")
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
    root.after(120, poll_queue)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(launch_desktop_app())
