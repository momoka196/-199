#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
coach_viewer.py
===============
基于 `flex_demand_coach.py` 扩展的本地浏览器控制台与“导入之前学的”统一可浏览视图。
使用纯 Python 标准库（http.server.ThreadingHTTPServer）启动本地 HTTP 服务，
直接复用 flex_demand_coach.py 的多角色档案、错题/好动作 JSONL 记忆库、五维度动作拆解、
ComfyUI 三 LoRA 串接出图与 PNG chunk（prompt + workflow）回读验证逻辑。

铁律遵守：
- 严格隔离内置体型段：本脚本、API 与页面绝不读取、打印、展示、增删或拼接任何体型/骨架/年龄词。
- 保留全部固定底模/编码器/三 LoRA 顺序与权重（0.55）/采样/768x1024/禁用 upper body/完整闭环验证。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

# 确保同目录下的 flex_demand_coach 可被直接导入
THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import flex_demand_coach as coach  # noqa: E402


# ==============================================================================
# 1. 状态聚合与本地服务上下文
# ==============================================================================

class ViewerContext:
    def __init__(
        self,
        memory_path: Path,
        profiles_path: Path,
        localstorage_path: Path,
        output_dir: Path,
        comfyui_server: str,
    ):
        self.memory_path = Path(memory_path)
        self.profiles_path = Path(profiles_path)
        self.localstorage_path = Path(localstorage_path)
        self.output_dir = Path(output_dir)
        self.comfyui_server = comfyui_server.rstrip("/")

    def load_memory(self) -> coach.MemoryBank:
        return coach.MemoryBank(self.memory_path)

    def load_profiles(self):
        ls_arg = str(self.localstorage_path) if self.localstorage_path.exists() else None
        return coach.load_merged_profiles(self.profiles_path, ls_arg)

    def scan_outputs(self) -> List[Dict[str, Any]]:
        if not self.output_dir.exists():
            return []
        items: List[Dict[str, Any]] = []
        pngs = sorted(self.output_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in pngs[:60]:
            stat = p.stat()
            entry: Dict[str, Any] = {
                "filename": p.name,
                "size_kb": round(stat.st_size / 1024, 1),
                "mtime": int(stat.st_mtime),
            }
            try:
                ver = coach.verify_png_metadata(p)
                entry["verified"] = True
                entry["has_prompt"] = ver["has_prompt"]
                entry["has_workflow"] = ver["has_workflow"]
                entry["seed"] = ver["seed"]
                entry["workflow_node_count"] = ver["workflow_node_count"]
            except ValueError as exc:
                entry["verified"] = False
                entry["verify_error"] = str(exc)
            items.append(entry)
        return items

    def get_state_payload(self) -> Dict[str, Any]:
        mem = self.load_memory()
        chars, outfits = self.load_profiles()
        # 严格过滤：不返回任何体型相关字段
        safe_chars = {}
        for cid, p in chars.items():
            safe_chars[cid] = {
                "id": p.get("id", cid),
                "name": p.get("name", cid),
                "aliases": p.get("aliases", []),
                "identity_layer": p.get("identity_layer", ""),
                "forbidden_tags": p.get("forbidden_tags", ""),
                "default_outfit": p.get("default_outfit", "softgirl_sailor"),
                "notes": p.get("notes", ""),
                "source": p.get("source", "builtin"),
            }
        return {
            "fixed_config": {
                "models": coach.FIXED_MODELS,
                "loras": coach.FIXED_LORAS,
                "sampler": coach.FIXED_SAMPLER,
                "latent": coach.FIXED_LATENT,
                "comfyui_server": self.comfyui_server,
                "memory_path": str(self.memory_path),
                "output_dir": str(self.output_dir),
                "localstorage_active": self.localstorage_path.exists(),
            },
            "characters": safe_chars,
            "outfits": outfits,
            "memory": {
                "mistakes": mem.mistakes(),
                "good_poses": mem.good_poses(),
                "total": len(mem.records),
            },
            "outputs": self.scan_outputs(),
        }

    def apply_localstorage_override(self, raw_json_text: str) -> Dict[str, Any]:
        """
        接收页面导出的 localStorage JSON 并保存为 studio_localstorage.json：
        - 严格剥离任何 shared / bodyType 字段，绝不读取、存储或展示内置体型段；
        - 对每个角色的 appearance 与 forbiddenTags 执行铁律一检查。
        """
        parsed = json.loads(raw_json_text)
        if not isinstance(parsed, dict):
            raise ValueError("localStorage 配置必须是 JSON 对象")

        def strip_body_fields(obj: Any) -> Any:
            if isinstance(obj, dict):
                cleaned: Dict[str, Any] = {}
                for k, v in obj.items():
                    if k.lower() in ("shared", "bodytype", "body_type", "shared_body_type_string"):
                        continue
                    cleaned[k] = strip_body_fields(v)
                return cleaned
            if isinstance(obj, list):
                return [strip_body_fields(x) for x in obj]
            return obj

        sanitized_obj = strip_body_fields(parsed)
        temp_chars: Dict[str, Dict[str, Any]] = {}
        coach._ingest_localstorage_characters(sanitized_obj, temp_chars)
        if not temp_chars:
            raise ValueError("未在 JSON 中找到有效的 characters 配置字段")

        for cid, prof in temp_chars.items():
            if prof.get("identity_layer"):
                coach.check_forbidden_body_age_only(prof["identity_layer"], f"页面角色 {cid} 外貌层")
            if prof.get("forbidden_tags"):
                coach.check_forbidden_body_age_only(prof["forbidden_tags"], f"页面角色 {cid} 专属负向")

        self.localstorage_path.parent.mkdir(parents=True, exist_ok=True)
        self.localstorage_path.write_text(
            json.dumps(sanitized_obj, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return {
            "saved_path": str(self.localstorage_path),
            "overridden_characters": list(temp_chars.keys()),
        }


# ==============================================================================
# 2. 单文件控制台 HTML/CSS/JS（纯中文界面，零外部 CDN）
# ==============================================================================

CONSOLE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Anima 多角色动作教练 & 记忆库控制台</title>
  <style>
    :root {
      --bg: #0f1117;
      --panel: #171b24;
      --panel-2: #1f2532;
      --border: #2c3446;
      --text: #e6ebf5;
      --muted: #96a2ba;
      --accent: #6ea8fe;
      --ok: #3dd68c;
      --warn: #f5b942;
      --err: #ff6b6b;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      line-height: 1.5;
    }
    header {
      padding: 16px 24px;
      border-bottom: 1px solid var(--border);
      background: #131720;
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      justify-content: space-between;
    }
    header h1 { margin: 0; font-size: 18px; font-weight: 600; }
    .sub-note { font-size: 12px; color: var(--muted); }
    .lock-bar {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      padding: 10px 24px;
      background: #12161e;
      border-bottom: 1px solid var(--border);
      font-size: 12px;
      font-family: var(--mono);
      color: var(--muted);
    }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 4px;
      border: 1px solid var(--border);
      background: var(--panel);
      font-size: 12px;
    }
    .badge.ok { border-color: rgba(61,214,140,0.4); color: var(--ok); }
    .badge.warn { border-color: rgba(245,185,66,0.4); color: var(--warn); }
    .badge.err { border-color: rgba(255,107,107,0.4); color: var(--err); }
    .badge.accent { border-color: rgba(110,168,254,0.4); color: var(--accent); }
    nav.tabs {
      display: flex;
      gap: 6px;
      padding: 12px 24px 0;
      border-bottom: 1px solid var(--border);
      background: #131720;
      flex-wrap: wrap;
    }
    nav.tabs button {
      background: transparent;
      color: var(--muted);
      border: 1px solid transparent;
      border-bottom: none;
      padding: 9px 16px;
      cursor: pointer;
      border-radius: 6px 6px 0 0;
      font-size: 14px;
      font-weight: 500;
    }
    nav.tabs button.active {
      background: var(--bg);
      color: var(--text);
      border-color: var(--border);
    }
    main { padding: 20px 24px 48px; max-width: 1400px; margin: 0 auto; }
    section.tab-panel { display: none; }
    section.tab-panel.active { display: block; }
    .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 16px; }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
      margin-bottom: 16px;
    }
    .card h2, .card h3 { margin: 0 0 10px; font-size: 15px; }
    label { display: block; font-size: 12px; color: var(--muted); margin: 10px 0 4px; }
    input[type="text"], input[type="number"], select, textarea {
      width: 100%;
      background: var(--panel-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 10px;
      font-size: 13px;
      font-family: inherit;
    }
    textarea { min-height: 92px; font-family: var(--mono); resize: vertical; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    .row > * { flex: 1; min-width: 140px; }
    button.btn {
      background: var(--accent);
      color: #09111f;
      border: none;
      border-radius: 6px;
      padding: 8px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }
    button.btn.secondary {
      background: var(--panel-2);
      color: var(--text);
      border: 1px solid var(--border);
    }
    button.btn.danger {
      background: rgba(255,107,107,0.16);
      color: var(--err);
      border: 1px solid rgba(255,107,107,0.4);
    }
    button.btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .mono { font-family: var(--mono); font-size: 12px; word-break: break-word; }
    .item-card {
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      margin-bottom: 10px;
    }
    .item-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 6px;
    }
    .kv { font-size: 12px; margin: 4px 0; }
    .kv strong { color: var(--muted); font-weight: 500; }
    pre.codebox {
      background: #0c0e14;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px;
      font-family: var(--mono);
      font-size: 12px;
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 280px;
      overflow: auto;
    }
    .gallery {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
      gap: 14px;
    }
    .img-card {
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }
    .img-card img {
      width: 100%;
      aspect-ratio: 3 / 4;
      object-fit: cover;
      background: #0a0c10;
    }
    .img-card .body { padding: 10px; font-size: 12px; }
    .status-msg { margin-top: 8px; font-size: 13px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Anima 多角色动作拆解教练 & 记忆库控制台</h1>
      <div class="sub-note">统一浏览历史错题/好动作、批量导入之前学过的经验、四角色防串词调度与 ComfyUI PNG 元数据回读闭环</div>
    </div>
    <button class="btn secondary" onclick="refreshState()">刷新全部数据</button>
  </header>

  <div class="lock-bar" id="lockBar">正在加载固定铁律配置...</div>

  <nav class="tabs">
    <button class="active" data-tab="tab-memory" onclick="switchTab('tab-memory')">1. 记忆库与导入之前学的</button>
    <button data-tab="tab-chars" onclick="switchTab('tab-chars')">2. 四角色档案与页面覆盖</button>
    <button data-tab="tab-coach" onclick="switchTab('tab-coach')">3. 灵活动作拆解与出图</button>
    <button data-tab="tab-outputs" onclick="switchTab('tab-outputs')">4. 成图画廊与 PNG 回读校验</button>
  </nav>

  <main>
    <!-- Tab 1: 记忆库与导入之前学的 -->
    <section id="tab-memory" class="tab-panel active">
      <div class="grid-2">
        <div class="card">
          <h2>导入之前学的（JSONL / JSON / 经验笔记）</h2>
          <div class="sub-note">支持上传文件或直接粘贴：JSONL 行、JSON 数组/对象、或“错题: 触发词 -> 修正 | 原因: ...” / “好动作: 关键词 | tag1, tag2 | 说明”。导入时自动去重并校验铁律。</div>
          <label>选择本地文件导入（.jsonl / .json / .txt / .md）</label>
          <input type="file" id="importFileInput" accept=".jsonl,.json,.txt,.md" onchange="handleImportFile(event)" />
          <div class="row">
            <div>
              <label>默认作用范围（未在条目中指定 character 时）</label>
              <select id="importDefaultChar"></select>
            </div>
            <div>
              <label>默认条目类型</label>
              <select id="importDefaultKind">
                <option value="auto">自动识别（推荐）</option>
                <option value="mistake">错题 / 避坑记录</option>
                <option value="good_pose">好动作片段</option>
              </select>
            </div>
          </div>
          <label>粘贴待导入内容</label>
          <textarea id="importRawText" placeholder='示例1 (JSONL): {"kind":"mistake","character":"char-lan","triggers":["looking back"],"fix":"正面坐姿改用 head tilted slightly","reason":"避免颈椎扭曲"}
示例2 (文本): 错题: spread legs -> 必须补充 knees raised, bent knees, feet together in front | 原因: 避免平摊僵硬
示例3 (文本): 好动作: 窗边坐姿 | sitting on bed, leaning back slightly, one arm behind for support | 强调重心支撑'></textarea>
          <div class="row" style="margin-top:10px;">
            <button class="btn" onclick="submitImportMemory()">立即导入并合并进记忆库</button>
            <button class="btn secondary" onclick="fillImportSample()">填入示例格式</button>
          </div>
          <div id="importResult" class="status-msg"></div>
        </div>

        <div class="card">
          <h2>快速手动录入单条记录</h2>
          <div class="row">
            <div>
              <label>记录类型</label>
              <select id="quickKind" onchange="toggleQuickKind()">
                <option value="mistake">错题 / 踩坑记录</option>
                <option value="good_pose">好动作片段</option>
              </select>
            </div>
            <div>
              <label>作用范围</label>
              <select id="quickChar"></select>
            </div>
            <div>
              <label>动作维度分类</label>
              <select id="quickCategory">
                <option value="limbs_spatial">手脚与肢体空间关系</option>
                <option value="torso_and_support">躯干与重心支撑</option>
                <option value="head_and_gaze">头部与视线神态</option>
                <option value="framing_and_posture">镜头与坐姿范围</option>
                <option value="lighting_and_atmosphere">光影与环境氛围</option>
                <option value="global">全局通用</option>
              </select>
            </div>
          </div>
          <div id="quickMistakeFields">
            <label>触发错题词（英文逗号分隔）</label>
            <input type="text" id="quickTriggers" placeholder="如: spread legs, leaning back" />
            <label>修正方法</label>
            <input type="text" id="quickFix" placeholder="如: 补充 knees raised, feet together in front" />
            <label>错误原因</label>
            <input type="text" id="quickReason" placeholder="如: 孤立写法会导致腿部僵硬或手悬空" />
          </div>
          <div id="quickGoodFields" style="display:none;">
            <label>检索关键词（中英文逗号分隔）</label>
            <input type="text" id="quickKeywords" placeholder="如: 草神, 坐姿, 床边, sitting" />
            <label>动作标签（英文逗号分隔，严禁含 upper body 或体型词）</label>
            <input type="text" id="quickTags" placeholder="如: knees raised, bent knees, feet together in front" />
            <label>防僵硬说明</label>
            <input type="text" id="quickNote" placeholder="如: 形成三维支撑三角，防止膝脚平摊" />
          </div>
          <div style="margin-top:12px;">
            <button class="btn" onclick="submitQuickMemory()">保存单条记录</button>
          </div>
          <div id="quickResult" class="status-msg"></div>
        </div>
      </div>

      <div class="card">
        <div class="item-head">
          <h2>统一可浏览记忆库（共 <span id="memTotalCount">0</span> 条）</h2>
          <div class="row" style="max-width:680px; width:100%;">
            <input type="text" id="memSearchInput" placeholder="搜索触发词 / 标签 / 原因 / 修正..." oninput="renderMemoryList()" />
            <select id="memKindFilter" onchange="renderMemoryList()" style="max-width:140px;">
              <option value="all">全部类型</option>
              <option value="mistake">仅错题</option>
              <option value="good_pose">仅好动作</option>
            </select>
            <select id="memCharFilter" onchange="renderMemoryList()" style="max-width:170px;"></select>
          </div>
        </div>
        <div id="memoryListContainer"></div>
      </div>
    </section>

    <!-- Tab 2: 四角色档案与页面覆盖 -->
    <section id="tab-chars" class="tab-panel">
      <div class="card">
        <h2>页面 localStorage 自定义角色配置覆盖（严格隔离内置体型段）</h2>
        <div class="sub-note">若你在页面 localStorage 存过自定义角色配置，可粘贴导出的 JSON 或上传文件覆盖默认四角色；导入时会自动剥离任何体型字段，以页面实际外貌与 forbiddenTags 为准。</div>
        <div class="row" style="margin-top:8px;">
          <input type="file" id="lsFileInput" accept=".json" onchange="handleLsFile(event)" />
          <button class="btn" onclick="submitLocalStorage()">应用页面配置覆盖</button>
        </div>
        <textarea id="lsRawText" style="margin-top:8px;" placeholder='粘贴导出的页面配置 JSON（如 {"characters":[{"id":"char-lan","name":"蓝","appearance":"...","forbiddenTags":"..."}]}）'></textarea>
        <div id="lsResult" class="status-msg"></div>
      </div>

      <div class="card">
        <h2>正式角色档案与专属防串词负向（CHARACTER_PROFILES）</h2>
        <div id="charactersGrid" class="grid-2"></div>
      </div>

      <div class="card">
        <h2>服装预设（OUTFIT_PRESETS）</h2>
        <div id="outfitsList"></div>
      </div>
    </section>

    <!-- Tab 3: 灵活动作拆解与出图 -->
    <section id="tab-coach" class="tab-panel">
      <div class="card">
        <h2>五维度灵活动作拆解 & 防复发审计</h2>
        <div class="row">
          <div>
            <label>选择角色（自动并入该角色专属 forbiddenTags 到负向）</label>
            <select id="coachChar"></select>
          </div>
          <div>
            <label>选择服装预设</label>
            <select id="coachOutfit"></select>
          </div>
          <div>
            <label>构图偏好</label>
            <select id="coachFraming">
              <option value="auto">自动判断（推荐）</option>
              <option value="sitting">坐姿 / 全身空间</option>
              <option value="waist">半身（medium shot, from waist up）</option>
              <option value="closeup">头像 / 特写（close-up, portrait）</option>
            </select>
          </div>
          <div>
            <label>ComfyUI 服务地址</label>
            <input type="text" id="comfyServerInput" value="http://127.0.0.1:8188" />
          </div>
        </div>
        <label>自定义服装层（留空则使用上方选定服装预设；严禁含体型/年龄词）</label>
        <input type="text" id="coachCustomOutfit" placeholder="留空使用默认/选定预设..." />
        <label>自然语言需求描述</label>
        <textarea id="coachDemand" style="min-height:68px;">模仿草神坐姿：双腿向前张开、双膝抬起、脚在前方内侧靠拢、上半身微后靠、单手在身后床面撑住重心、头部微偏半睁眼</textarea>
        <label>抓取到的参考 Tag（可选，逗号分隔；会自动清洗冲突角色特征、体型词与 upper body）</label>
        <input type="text" id="coachTags" placeholder="如: upper body, sitting on bed, spread legs" />
        <div class="row" style="margin-top:12px;">
          <button class="btn" onclick="runCoach()">拆解生成 4 组差异化候选</button>
          <button class="btn secondary" onclick="runQuickAudit()">仅审计当前抓取 Tag</button>
          <input type="number" id="genSeedInput" placeholder="Seed（留空随机）" style="max-width:180px;" />
        </div>
        <div id="coachStatus" class="status-msg"></div>
      </div>

      <div id="coachSanitizeBox" class="card" style="display:none;"></div>
      <div id="coachCandidatesBox"></div>
      <div id="genResultBox" class="card" style="display:none;"></div>
    </section>

    <!-- Tab 4: 成图画廊与 PNG 回读校验 -->
    <section id="tab-outputs" class="tab-panel">
      <div class="card">
        <div class="item-head">
          <h2>成图画廊与 PNG Chunk 双字段（prompt + workflow）回读验证</h2>
          <button class="btn secondary" onclick="refreshState()">重新扫描输出目录</button>
        </div>
        <div id="outputsGallery" class="gallery"></div>
      </div>
      <div id="pngVerifyDetail" class="card" style="display:none;"></div>
    </section>
  </main>

  <script>
    let APP_STATE = null;

    function escapeHtml(str) {
      return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function switchTab(tabId) {
      document.querySelectorAll("nav.tabs button").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.tab === tabId);
      });
      document.querySelectorAll("section.tab-panel").forEach(sec => {
        sec.classList.toggle("active", sec.id === tabId);
      });
    }

    async function apiJson(url, options = {}) {
      const resp = await fetch(url, {
        headers: { "Content-Type": "application/json" },
        ...options,
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.error || `HTTP ${resp.status}`);
      }
      return data;
    }

    async function refreshState() {
      try {
        APP_STATE = await apiJson("/api/state");
        renderLockBar();
        populateSelects();
        renderMemoryList();
        renderCharactersAndOutfits();
        renderOutputsGallery();
      } catch (err) {
        alert("加载状态失败: " + err.message);
      }
    }

    function renderLockBar() {
      const cfg = APP_STATE.fixed_config;
      const loras = cfg.loras.map(l => `${l.lora_name} (${l.strength_model.toFixed(2)}/${l.strength_clip.toFixed(2)})`).join(" → ");
      document.getElementById("lockBar").innerHTML = `
        <span class="badge accent">UNET: ${escapeHtml(cfg.models.unet_name)}</span>
        <span class="badge accent">CLIP: ${escapeHtml(cfg.models.clip_name)} (${escapeHtml(cfg.models.clip_type)})</span>
        <span class="badge accent">VAE: ${escapeHtml(cfg.models.vae_name)}</span>
        <span class="badge">LoRA 链: ${escapeHtml(loras)}</span>
        <span class="badge">采样: ${cfg.sampler.steps} steps / CFG ${cfg.sampler.cfg} / ${cfg.sampler.sampler_name} / ${cfg.sampler.scheduler} / ${cfg.latent.width}×${cfg.latent.height}</span>
        <span class="badge ok">内置体型段：严格隔离</span>
        ${cfg.localstorage_active ? '<span class="badge warn">已启用页面 localStorage 角色覆盖</span>' : ''}
      `;
      const serverInput = document.getElementById("comfyServerInput");
      if (serverInput && !serverInput.dataset.edited) {
        serverInput.value = cfg.comfyui_server;
      }
    }

    function populateSelects() {
      const chars = Object.values(APP_STATE.characters);
      const charOptsAll = [`<option value="">全部范围</option>`, `<option value="*">* 全局规则</option>`]
        .concat(chars.map(c => `<option value="${escapeHtml(c.id)}">${escapeHtml(c.name)} (${escapeHtml(c.id)})</option>`))
        .join("");
      const charOptsScope = [`<option value="*">* 全局通用</option>`]
        .concat(chars.map(c => `<option value="${escapeHtml(c.id)}">${escapeHtml(c.name)} (${escapeHtml(c.id)})</option>`))
        .join("");

      const prevMemChar = document.getElementById("memCharFilter").value;
      document.getElementById("memCharFilter").innerHTML = charOptsAll;
      if (prevMemChar) document.getElementById("memCharFilter").value = prevMemChar;

      document.getElementById("importDefaultChar").innerHTML = charOptsScope;
      document.getElementById("quickChar").innerHTML = charOptsScope;

      const prevCoachChar = document.getElementById("coachChar").value;
      document.getElementById("coachChar").innerHTML = chars
        .map(c => `<option value="${escapeHtml(c.id)}">${escapeHtml(c.name)} (${escapeHtml(c.id)})</option>`)
        .join("");
      if (prevCoachChar && APP_STATE.characters[prevCoachChar]) {
        document.getElementById("coachChar").value = prevCoachChar;
      }

      const outfits = Object.values(APP_STATE.outfits);
      document.getElementById("coachOutfit").innerHTML = outfits
        .map(o => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.name)} (${escapeHtml(o.id)})</option>`)
        .join("");
    }

    function renderMemoryList() {
      if (!APP_STATE) return;
      const q = document.getElementById("memSearchInput").value.trim().toLowerCase();
      const kindFilter = document.getElementById("memKindFilter").value;
      const charFilter = document.getElementById("memCharFilter").value.trim().toLowerCase();

      const combined = [
        ...APP_STATE.memory.mistakes,
        ...APP_STATE.memory.good_poses,
      ];
      document.getElementById("memTotalCount").textContent = String(combined.length);

      const filtered = combined.filter(rec => {
        if (kindFilter !== "all" && rec.kind !== kindFilter) return false;
        const rc = String(rec.character || "*").toLowerCase();
        if (charFilter === "*" && rc !== "*") return false;
        if (charFilter && charFilter !== "*" && rc !== charFilter && rc !== "*") return false;
        if (q && !JSON.stringify(rec).toLowerCase().includes(q)) return false;
        return true;
      });

      const container = document.getElementById("memoryListContainer");
      if (filtered.length === 0) {
        container.innerHTML = `<div class="sub-note">当前筛选条件下无记忆记录。</div>`;
        return;
      }

      container.innerHTML = filtered.map(rec => {
        const isMistake = rec.kind === "mistake";
        const scope = rec.character || "*";
        const src = rec.source || "内置";
        return `
          <div class="item-card">
            <div class="item-head">
              <div>
                <span class="badge ${isMistake ? 'err' : 'ok'}">${isMistake ? '错题 / 避坑' : '好动作片段'}</span>
                <span class="badge accent">${escapeHtml(rec.id || '')}</span>
                <span class="badge">范围: ${escapeHtml(scope === '*' ? '* 全局' : scope)}</span>
                <span class="badge">维度: ${escapeHtml(rec.category || '-')}</span>
                <span class="badge">来源: ${escapeHtml(src)}</span>
              </div>
              <button class="btn danger" style="padding:4px 10px;font-size:12px;" onclick="deleteMemoryRecord('${escapeHtml(rec.id)}')">删除</button>
            </div>
            ${isMistake ? `
              <div class="kv"><strong>触发词：</strong><span class="mono">${escapeHtml((rec.triggers || []).join(", "))}</span></div>
              ${(rec.require_any_companion && rec.require_any_companion.length) ? `<div class="kv"><strong>需伴随支撑/空间词：</strong><span class="mono">${escapeHtml(rec.require_any_companion.join(", "))}</span></div>` : ''}
              ${(rec.conflict_pair && rec.conflict_pair.length) ? `<div class="kv"><strong>冲突词对：</strong><span class="mono">${escapeHtml(rec.conflict_pair.join(" + "))}</span></div>` : ''}
              <div class="kv"><strong>错误原因：</strong>${escapeHtml(rec.reason || '')}</div>
              <div class="kv"><strong>修正方法：</strong>${escapeHtml(rec.fix || '')}</div>
            ` : `
              <div class="kv"><strong>关键词：</strong>${escapeHtml((rec.keywords || []).join(", "))}</div>
              <div class="kv"><strong>动作标签：</strong><span class="mono">${escapeHtml((rec.tags || []).join(", "))}</span></div>
              <div class="kv"><strong>防僵硬说明：</strong>${escapeHtml(rec.note || '')}</div>
            `}
          </div>
        `;
      }).join("");
    }

    function renderCharactersAndOutfits() {
      const chars = Object.values(APP_STATE.characters);
      document.getElementById("charactersGrid").innerHTML = chars.map(c => `
        <div class="item-card">
          <div class="item-head">
            <strong>${escapeHtml(c.name)} <span class="mono">(${escapeHtml(c.id)})</span></strong>
            <span class="badge ${c.source === 'page_localstorage' ? 'warn' : 'accent'}">${escapeHtml(c.source || 'builtin')}</span>
          </div>
          <div class="kv"><strong>默认服装：</strong>${escapeHtml(c.default_outfit)}</div>
          <div class="kv"><strong>外貌层（appearance）：</strong><div class="mono" style="margin-top:4px;color:#cfe2ff;">${escapeHtml(c.identity_layer)}</div></div>
          <div class="kv" style="margin-top:8px;"><strong>专属防串负向（forbiddenTags）：</strong><div class="mono" style="margin-top:4px;color:#ffb4b4;">${escapeHtml(c.forbidden_tags || '无')}</div></div>
          ${c.notes ? `<div class="kv" style="margin-top:6px;"><strong>区分要点：</strong>${escapeHtml(c.notes)}</div>` : ''}
        </div>
      `).join("");

      const outfits = Object.values(APP_STATE.outfits);
      document.getElementById("outfitsList").innerHTML = outfits.map(o => `
        <div class="item-card">
          <div class="item-head"><strong>${escapeHtml(o.name)} (${escapeHtml(o.id)})</strong></div>
          <div class="mono">${escapeHtml(o.outfit_layer)}</div>
        </div>
      `).join("");
    }

    function renderOutputsGallery() {
      const gallery = document.getElementById("outputsGallery");
      const outputs = APP_STATE.outputs || [];
      if (outputs.length === 0) {
        gallery.innerHTML = `<div class="sub-note">输出目录暂无 PNG 图片。可在第 3 页执行 ComfyUI 出图后在此预览并验证元数据。</div>`;
        return;
      }
      gallery.innerHTML = outputs.map(o => `
        <div class="img-card">
          <img src="/outputs/${encodeURIComponent(o.filename)}" alt="${escapeHtml(o.filename)}" loading="lazy" />
          <div class="body">
            <div class="mono" style="margin-bottom:6px;">${escapeHtml(o.filename)}</div>
            <div style="margin-bottom:6px;">
              ${o.verified
                ? `<span class="badge ok">PNG 校验通过</span> <span class="badge">Seed: ${escapeHtml(o.seed)}</span>`
                : `<span class="badge err">PNG 校验异常</span>`}
            </div>
            <div class="kv">prompt: ${o.has_prompt ? '有' : '缺'} | workflow: ${o.has_workflow ? '有' : '缺'} | ${o.size_kb} KB</div>
            <button class="btn secondary" style="width:100%;margin-top:6px;" onclick="verifyPngDetail('${escapeHtml(o.filename)}')">回读查看 PNG Chunk 详情</button>
          </div>
        </div>
      `).join("");
    }

    function handleImportFile(ev) {
      const file = ev.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => { document.getElementById("importRawText").value = reader.result || ""; };
      reader.readAsText(file, "utf-8");
    }

    function fillImportSample() {
      document.getElementById("importRawText").value = [
        '{"kind":"mistake","character":"char-lan","triggers":["looking away","from behind"],"fix":"正面坐姿保留视线交互，用 head tilted slightly, sidelong glance","reason":"背影回头在低双马尾长发下容易遮挡面部特征"}',
        '错题: hand on hip -> 单手后撑时另一只手轻搭膝侧或大腿，不强加叉腰 | 原因: 后靠坐姿强行叉腰会造成肩膀扭曲',
        '好动作: 坐姿, 床边, 慵懒 | sitting on bed, leaning back slightly, one arm extended behind, palm pressing into mattress for support, knees raised, feet together in front | 草神式三角重心坐姿模板'
      ].join("\n");
    }

    async function submitImportMemory() {
      const box = document.getElementById("importResult");
      const rawText = document.getElementById("importRawText").value;
      if (!rawText.trim()) {
        box.innerHTML = `<span class="badge warn">请先粘贴或选择文件</span>`;
        return;
      }
      try {
        const res = await apiJson("/api/import-memory", {
          method: "POST",
          body: JSON.stringify({
            raw_text: rawText,
            default_character: document.getElementById("importDefaultChar").value,
            default_kind: document.getElementById("importDefaultKind").value,
          }),
        });
        let html = `<span class="badge ok">导入成功 ${res.imported_count} 条</span> <span class="badge">去重跳过 ${res.skipped_count} 条</span>`;
        if (res.rejected && res.rejected.length) {
          html += ` <span class="badge err">拦截 ${res.rejected.length} 条</span>` +
            `<pre class="codebox" style="margin-top:8px;">${escapeHtml(JSON.stringify(res.rejected, null, 2))}</pre>`;
        }
        box.innerHTML = html;
        await refreshState();
      } catch (err) {
        box.innerHTML = `<span class="badge err">导入失败: ${escapeHtml(err.message)}</span>`;
      }
    }

    function toggleQuickKind() {
      const isMistake = document.getElementById("quickKind").value === "mistake";
      document.getElementById("quickMistakeFields").style.display = isMistake ? "block" : "none";
      document.getElementById("quickGoodFields").style.display = isMistake ? "none" : "block";
    }

    async function submitQuickMemory() {
      const box = document.getElementById("quickResult");
      const kind = document.getElementById("quickKind").value;
      const character = document.getElementById("quickChar").value;
      const category = document.getElementById("quickCategory").value;
      try {
        if (kind === "mistake") {
          const res = await apiJson("/api/memory/mistake", {
            method: "POST",
            body: JSON.stringify({
              character, category,
              triggers: document.getElementById("quickTriggers").value,
              fix: document.getElementById("quickFix").value,
              reason: document.getElementById("quickReason").value,
            }),
          });
          box.innerHTML = `<span class="badge ok">已保存错题 ${escapeHtml(res.saved.id)}</span>`;
        } else {
          const res = await apiJson("/api/memory/good", {
            method: "POST",
            body: JSON.stringify({
              character, category,
              keywords: document.getElementById("quickKeywords").value,
              tags: document.getElementById("quickTags").value,
              note: document.getElementById("quickNote").value,
            }),
          });
          box.innerHTML = `<span class="badge ok">已保存好动作 ${escapeHtml(res.saved.id)}</span>`;
        }
        await refreshState();
      } catch (err) {
        box.innerHTML = `<span class="badge err">${escapeHtml(err.message)}</span>`;
      }
    }

    async function deleteMemoryRecord(id) {
      try {
        await apiJson("/api/memory/delete", {
          method: "POST",
          body: JSON.stringify({ id }),
        });
        await refreshState();
      } catch (err) {
        alert("删除失败: " + err.message);
      }
    }

    function handleLsFile(ev) {
      const file = ev.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => { document.getElementById("lsRawText").value = reader.result || ""; };
      reader.readAsText(file, "utf-8");
    }

    async function submitLocalStorage() {
      const box = document.getElementById("lsResult");
      try {
        const res = await apiJson("/api/localstorage/apply", {
          method: "POST",
          body: JSON.stringify({ raw_json: document.getElementById("lsRawText").value }),
        });
        box.innerHTML = `<span class="badge ok">已覆盖角色: ${escapeHtml(res.overridden_characters.join(", "))}</span>`;
        await refreshState();
      } catch (err) {
        box.innerHTML = `<span class="badge err">${escapeHtml(err.message)}</span>`;
      }
    }

    async function runQuickAudit() {
      const status = document.getElementById("coachStatus");
      try {
        const res = await apiJson("/api/audit", {
          method: "POST",
          body: JSON.stringify({
            character: document.getElementById("coachChar").value,
            outfit: document.getElementById("coachOutfit").value,
            custom_outfit: document.getElementById("coachCustomOutfit").value,
            pose: document.getElementById("coachTags").value,
          }),
        });
        status.innerHTML = `<pre class="codebox">${escapeHtml(res.report_text)}</pre>`;
      } catch (err) {
        status.innerHTML = `<span class="badge err">${escapeHtml(err.message)}</span>`;
      }
    }

    async function runCoach() {
      const status = document.getElementById("coachStatus");
      status.innerHTML = `<span class="badge accent">正在五维度拆解与记忆库匹配...</span>`;
      try {
        const res = await apiJson("/api/coach", {
          method: "POST",
          body: JSON.stringify({
            character: document.getElementById("coachChar").value,
            outfit: document.getElementById("coachOutfit").value,
            custom_outfit: document.getElementById("coachCustomOutfit").value,
            demand: document.getElementById("coachDemand").value,
            tags: document.getElementById("coachTags").value,
            framing: document.getElementById("coachFraming").value,
          }),
        });
        status.innerHTML = `<span class="badge ok">已生成 ${res.candidates.length} 组差异化候选（已自动并入 ${escapeHtml(res.character.name)} 专属负向）</span>`;

        const sanBox = document.getElementById("coachSanitizeBox");
        sanBox.style.display = "block";
        sanBox.innerHTML = `
          <h3>抓取清洗、防串词与命中好动作参考</h3>
          <div class="kv"><strong>自动并入专属负向：</strong><span class="mono">${escapeHtml(res.character.forbidden_tags)}</span></div>
          ${res.sanitize_notes.length ? `<div class="kv"><strong>清洗提醒：</strong><ul>${res.sanitize_notes.map(n => `<li>${escapeHtml(n)}</li>`).join("")}</ul></div>` : ''}
          ${res.matched_good_poses.length ? `<div class="kv"><strong>命中历史好动作：</strong><ul>${res.matched_good_poses.map(g => `<li>[${escapeHtml(g.id)}] ${escapeHtml(g.tags.join(", "))} — ${escapeHtml(g.note)}</li>`).join("")}</ul></div>` : ''}
        `;

        const box = document.getElementById("coachCandidatesBox");
        box.innerHTML = res.candidates.map(c => {
          const dimsHtml = Object.entries(c.dimensions).map(([k, arr]) =>
            `<div class="kv"><strong>${escapeHtml(k)}：</strong><span class="mono">${escapeHtml(arr.join(", "))}</span></div>`
          ).join("");
          return `
            <div class="card">
              <div class="item-head">
                <h3>候选 ${c.index}: ${escapeHtml(c.title)}</h3>
                <div>
                  <span class="badge ${c.audit_passed ? 'ok' : 'err'}">${c.audit_passed ? '铁律审计 PASS' : '审计拦截 FAIL'}</span>
                  <button class="btn secondary" onclick="runGenerate(${c.index}, true)" data-pose="${escapeHtml(c.pose_layer)}">Dry-Run 预检</button>
                  <button class="btn" onclick="runGenerate(${c.index}, false)" data-pose="${escapeHtml(c.pose_layer)}">出图并回读验证 PNG</button>
                </div>
              </div>
              <div class="sub-note" style="margin-bottom:8px;">${escapeHtml(c.rationale)}</div>
              ${dimsHtml}
              <label>完整正向提示词（四层结构）</label>
              <pre class="codebox">${escapeHtml(c.positive_prompt)}</pre>
              <label>完整负向提示词（固定基线 + 角色专属防串负向）</label>
              <pre class="codebox">${escapeHtml(c.negative_prompt)}</pre>
            </div>
          `;
        }).join("");
        window._LAST_CANDIDATES = res.candidates;
      } catch (err) {
        status.innerHTML = `<span class="badge err">${escapeHtml(err.message)}</span>`;
      }
    }

    async function runGenerate(candIndex, dryRun) {
      const cand = (window._LAST_CANDIDATES || []).find(x => x.index === candIndex);
      if (!cand) return;
      const box = document.getElementById("genResultBox");
      box.style.display = "block";
      box.innerHTML = `<span class="badge accent">${dryRun ? '正在生成 Dry-Run 请求体...' : '正在提交 ComfyUI 出图、轮询并回读 PNG 元数据...'}</span>`;
      const seedVal = document.getElementById("genSeedInput").value.trim();
      try {
        const res = await apiJson("/api/generate", {
          method: "POST",
          body: JSON.stringify({
            character: document.getElementById("coachChar").value,
            outfit: document.getElementById("coachOutfit").value,
            custom_outfit: document.getElementById("coachCustomOutfit").value,
            pose: cand.pose_layer,
            server: document.getElementById("comfyServerInput").value.trim(),
            seed: seedVal ? Number(seedVal) : null,
            dry_run: dryRun,
          }),
        });
        box.innerHTML = `
          <h3>${dryRun ? 'Dry-Run 提交结构预览' : 'ComfyUI 出图 & PNG 元数据回读验证结果'}</h3>
          <span class="badge ok">${dryRun ? 'Dry-Run 就绪' : '已验证 prompt + workflow 双字段'}</span>
          <pre class="codebox" style="margin-top:8px;">${escapeHtml(JSON.stringify(res, null, 2))}</pre>
        `;
        if (!dryRun) await refreshState();
      } catch (err) {
        box.innerHTML = `<span class="badge err">执行失败: ${escapeHtml(err.message)}</span>`;
      }
    }

    async function verifyPngDetail(filename) {
      const detail = document.getElementById("pngVerifyDetail");
      detail.style.display = "block";
      try {
        const res = await apiJson(`/api/verify-png?filename=${encodeURIComponent(filename)}`);
        detail.innerHTML = `
          <h3>PNG 元数据回读核验报告：${escapeHtml(filename)}</h3>
          <pre class="codebox">${escapeHtml(JSON.stringify(res, null, 2))}</pre>
        `;
      } catch (err) {
        detail.innerHTML = `<span class="badge err">${escapeHtml(err.message)}</span>`;
      }
    }

    document.getElementById("comfyServerInput").addEventListener("input", (e) => {
      e.target.dataset.edited = "1";
    });
    refreshState();
  </script>
</body>
</html>
"""


# ==============================================================================
# 3. HTTP Handler
# ==============================================================================

def make_handler(ctx: ViewerContext):
    class CoachViewerHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html_text: str) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            # 静默常规访问日志，仅保留错误输出
            pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                self._send_html(CONSOLE_HTML)
                return

            if path == "/api/state":
                try:
                    self._send_json(HTTPStatus.OK, ctx.get_state_payload())
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if path == "/api/verify-png":
                qs = urllib.parse.parse_qs(parsed.query)
                filename = (qs.get("filename") or [""])[0]
                if not filename or "/" in filename or "\\" in filename or ".." in filename:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "非法文件名"})
                    return
                target = (ctx.output_dir / filename).resolve()
                if target.parent != ctx.output_dir.resolve() or not target.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"文件不存在: {filename}"})
                    return
                try:
                    info = coach.verify_png_metadata(target)
                    self._send_json(HTTPStatus.OK, info)
                except ValueError as exc:
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                return

            if path.startswith("/outputs/"):
                filename = urllib.parse.unquote(path[len("/outputs/"):])
                if not filename or "/" in filename or "\\" in filename or ".." in filename:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "非法路径"})
                    return
                target = (ctx.output_dir / filename).resolve()
                if target.parent != ctx.output_dir.resolve() or not target.exists() or target.suffix.lower() != ".png":
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "PNG 不存在"})
                    return
                data = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未知接口: {path}"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"请求体 JSON 解析失败: {exc}"})
                return

            try:
                if path == "/api/import-memory":
                    mem = ctx.load_memory()
                    res = mem.import_records_from_text(
                        raw_text=str(body.get("raw_text", "")),
                        default_character=str(body.get("default_character", "*")),
                        default_kind=str(body.get("default_kind", "auto")),
                        source_label="web_import",
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/memory/mistake":
                    mem = ctx.load_memory()
                    triggers = coach.split_tags(str(body.get("triggers", "")))
                    if not triggers:
                        raise ValueError("请填写至少一个触发词")
                    saved = mem.append(
                        {
                            "kind": "mistake",
                            "character": str(body.get("character", "*")),
                            "category": str(body.get("category", "global")),
                            "triggers": triggers,
                            "fix": str(body.get("fix", "")).strip() or "请结合铁律修正",
                            "reason": str(body.get("reason", "")).strip() or "手动录入",
                            "source": "web_manual",
                        }
                    )
                    self._send_json(HTTPStatus.OK, {"saved": saved})
                    return

                if path == "/api/memory/good":
                    mem = ctx.load_memory()
                    tags_str = str(body.get("tags", ""))
                    tags = coach.split_tags(tags_str)
                    if not tags:
                        raise ValueError("请填写至少一个动作标签")
                    if "upper body" in tags_str.lower():
                        raise ValueError("铁律二：好动作片段严禁包含 upper body")
                    coach.check_forbidden_body_age_only(tags_str, "好动作标签")
                    saved = mem.append(
                        {
                            "kind": "good_pose",
                            "character": str(body.get("character", "*")),
                            "category": str(body.get("category", "limbs_spatial")),
                            "keywords": coach.split_tags(str(body.get("keywords", ""))) or tags[:3],
                            "tags": tags,
                            "note": str(body.get("note", "")).strip() or "手动录入好动作",
                            "source": "web_manual",
                        }
                    )
                    self._send_json(HTTPStatus.OK, {"saved": saved})
                    return

                if path == "/api/memory/delete":
                    mem = ctx.load_memory()
                    ok = mem.delete_by_id(str(body.get("id", "")))
                    self._send_json(HTTPStatus.OK, {"deleted": ok})
                    return

                if path == "/api/localstorage/apply":
                    res = ctx.apply_localstorage_override(str(body.get("raw_json", "")))
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/audit":
                    mem = ctx.load_memory()
                    chars, outfits = ctx.load_profiles()
                    prof = coach.resolve_character_profile(str(body.get("character", "char-lan")), chars)
                    _oid, outfit_layer = coach.resolve_outfit_layer(
                        prof, outfits, body.get("outfit"), str(body.get("custom_outfit", ""))
                    )
                    report = coach.audit_pose_and_extras(
                        str(body.get("pose", "")),
                        mem,
                        char_profile=prof,
                        all_chars=chars,
                        outfit_layer=outfit_layer,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "passed": report.passed,
                            "report_text": report.format_text(),
                            "issues": [vars(i) for i in report.issues],
                        },
                    )
                    return

                if path == "/api/coach":
                    mem = ctx.load_memory()
                    chars, outfits = ctx.load_profiles()
                    prof = coach.resolve_character_profile(str(body.get("character", "char-lan")), chars)
                    oid, outfit_layer = coach.resolve_outfit_layer(
                        prof, outfits, body.get("outfit"), str(body.get("custom_outfit", ""))
                    )
                    res = coach.generate_pose_candidates(
                        demand=str(body.get("demand", "")),
                        scraped_tags=str(body.get("tags", "")),
                        memory=mem,
                        char_profile=prof,
                        all_chars=chars,
                        outfit_name=oid,
                        outfit_layer=outfit_layer,
                        framing_mode=str(body.get("framing", "auto")),
                        count=int(body.get("count", 4)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/generate":
                    mem = ctx.load_memory()
                    chars, outfits = ctx.load_profiles()
                    prof = coach.resolve_character_profile(str(body.get("character", "char-lan")), chars)
                    oid, outfit_layer = coach.resolve_outfit_layer(
                        prof, outfits, body.get("outfit"), str(body.get("custom_outfit", ""))
                    )
                    server = str(body.get("server") or ctx.comfyui_server).strip()
                    res = coach.run_comfyui_generation(
                        server_url=server,
                        char_profile=prof,
                        all_chars=chars,
                        outfit_id=oid,
                        outfit_layer=outfit_layer,
                        pose_layer=str(body.get("pose", "")),
                        memory=mem,
                        output_dir=ctx.output_dir,
                        seed=body.get("seed"),
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未知接口: {path}"})
            except (ValueError, RuntimeError, TimeoutError, urllib.error.URLError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return CoachViewerHandler


# ==============================================================================
# 4. 启动入口
# ==============================================================================

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="启动 Anima 动作教练 & 记忆库浏览器本地控制台")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认: 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认: 8765）")
    parser.add_argument("--memory", type=Path, default=coach.DEFAULT_MEMORY_PATH, help="JSONL 记忆库路径")
    parser.add_argument("--profiles", type=Path, default=coach.DEFAULT_PROFILES_PATH, help="外部角色配置路径")
    parser.add_argument("--localstorage-json", type=Path, default=coach.DEFAULT_LOCALSTORAGE_PATH, help="页面 localStorage 覆盖 JSON 路径")
    parser.add_argument("--output-dir", type=Path, default=Path("./outputs"), help="ComfyUI 成图下载目录")
    parser.add_argument("--server", default="http://127.0.0.1:8188", help="默认 ComfyUI 服务地址")
    parser.add_argument("--open", action="store_true", help="启动后自动用默认浏览器打开页面")
    args = parser.parse_args(argv)

    ctx = ViewerContext(
        memory_path=args.memory,
        profiles_path=args.profiles,
        localstorage_path=args.localstorage_json,
        output_dir=args.output_dir,
        comfyui_server=args.server,
    )
    # 预先确保记忆库存在
    ctx.load_memory()

    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(ctx))
    url = f"http://{args.host}:{args.port}/"
    print(f"[coach_viewer] 本地浏览器控制台已启动: {url}")
    print(f"[coach_viewer] 记忆库: {ctx.memory_path} | 成图目录: {ctx.output_dir} | ComfyUI: {ctx.comfyui_server}")
    print("按 Ctrl+C 停止服务。")

    if args.open:
        webbrowser.open(url)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[coach_viewer] 服务已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
