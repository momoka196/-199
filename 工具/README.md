# DP Coach Studio 使用说明（多角色动作拆解 · 记忆库 · ComfyUI 全链路工具）

本工具集位于 `工具/` 目录，提供**桌面端软件 (`dp_coach_app.py`)**、**命令行工具 (`flex_demand_coach.py`)** 与 **Windows `.exe` 一键打包 (`打包.bat` / `build_exe.py`)**，用于在严格锁定的 Anima 工作流底线下生成、审查并回读验证 ComfyUI 出图。

---

## 1. 目录与数据文件说明

| 文件 / 目录 | 作用 | 是否受 GitHub 拉取影响 |
| :--- | :--- | :--- |
| `工具/flex_demand_coach.py` | 核心引擎 & CLI（五维度拆解、底线审计、记忆库、ComfyUI 全链路与 PNG 校验） | 代码文件，随仓库更新 |
| `工具/outfit_extractor.py` | 备份包/合集服装词提取引擎（自动跳过 `0 bytes`/`.crswap`，隔离 `_私密区`） | 代码文件，随仓库更新 |
| `工具/dp_coach_app.py` | 现代化桌面客户端（默认柔和浅色主题，支持浅/深切换） | 代码文件，随仓库更新 |
| `工具/build_exe.py` / `工具/打包.bat` | PyInstaller 打包脚本（生成 `dist\DPCoachStudio\DPCoachStudio.exe`） | 代码文件，随仓库更新 |
| `工具/AI使用指南_添加错题与好动作.md` | **给 AI 与自己的错题/好动作与服装预设规范速查** | 文档文件，随仓库更新 |
| `flex_memory_bank.jsonl` | 本地错题与好动作记忆库（首次运行自动生成，已加入 `.gitignore`） | **不受影响**（保留本地数据） |
| `private_appearance.json` | 独立「私密外貌词」配置（支持按角色或全局 `*` 开关与编辑，已加入 `.gitignore`） | **不受影响**（保留本地数据） |
| `outfit_presets.json` | 公共服装预设库（内置 56 条官方服装 + 合集公开区提取，已加入 `.gitignore`） | **不受影响**（保留本地数据） |
| `private_outfit_presets.json` | `合集/_私密区` 隔离服装预设库（默认不与公共库混用，已加入 `.gitignore`） | **不受影响**（保留本地数据） |
| `character_profiles.json` / `studio_localstorage.json` | 可选角色/服装覆盖配置（自动忽略 `bodyType`，已加入 `.gitignore`） | **不受影响**（保留本地数据） |
| `outputs/` | ComfyUI 下载与 PNG 元数据校验输出目录（已加入 `.gitignore`） | **不受影响**（保留本地数据） |

> 提示：若打包成 `.exe` 运行，以上数据文件与 `outputs/` 会直接读写在 **`DPCoachStudio.exe` 同级目录**。

---

## 2. 不可更改的底层锁定配置与自由边界

### 固定底线（任何模式均不可改动）
1. **底模与编码器**：
   - `UNETLoader`: `anima-base-v1.0.safetensors`（`D:\ComfyUI\models\diffusion_models`）
   - `CLIPLoader`: `qwen_3_06b_base.safetensors`（`type=stable_diffusion`）
   - `VAELoader`: `qwen_image_vae.safetensors`
2. **三个 LoRA 串联顺序与权重（UNET 与 CLIP 同序串联）**：
   - `aki_style.safetensors`: `1.30 / 1.30`
   - `anima_chenbin_v4_walkingmeat.safetensors`: `0.55 / 0.60`（**必须是 `0.55`**）
   - `anima_guizhencao-000050V.safetensors`: `0.90 / 0.80`
3. **采样与标杆尺寸**：`steps=36`、`cfg=5.5`、`sampler_name=er_sde`、`scheduler=simple`、`denoise=1.0`、`832 × 1216`。
4. **仅锁人物角色卡与外貌词（含防串词）**：
   - 内置支持 `char-lan`（蓝）、`char-yi`（伊 / Ibuki，保留 `blunt bangs` 防串词例外）、`char-mari`（Mari）、`char-hoshino`（Hoshino）及各自专属 `forbiddenTags`。
   - 独立私密外貌词（`private_appearance.json`）默认全局选项为 `(narrow waist:1.6), (petite:1.7)`，支持自动保存与重新打包无损保留。
5. **完整出图闭环**：串接三 LoRA → `POST /prompt` 带 `extra_data.extra_pnginfo.workflow` → 轮询 `/history/{id}` → 下载 PNG → 回读验证 PNG 同时包含 `prompt` 和 `workflow`。

### 自由写作边界
- **除人物角色卡与外貌词（及安全底线禁词）外，其余姿态、构图、半身/特写、坐姿与穿搭细节均由 AI 与用户自由发挥**，记忆库中的相关条目仅作「柔性参考提醒」。

---

## 3. 快速启动与 `.exe` 打包

### 直接源码启动桌面端
```bash
pip install customtkinter pillow
python 工具/dp_coach_app.py
```

### 一键打包 Windows `.exe`
1. 双击运行 **`工具\打包.bat`**（或在终端执行 `python 工具/build_exe.py --onedir`）。
2. 打包输出位于 **`dist\DPCoachStudio\DPCoachStudio.exe`**（请整包保留 `dist\DPCoachStudio\` 文件夹）。
3. 将你原有的 `flex_memory_bank.jsonl` 放到 `DPCoachStudio.exe` 同级目录，或在桌面端 **「2. 记忆库」→「导入旧记忆文件」** 直接导入。

---

## 4. 从《可爱》备份包提取服装词与检索选用

```bash
# 1. 从备份压缩包或本地《可爱》目录提取服装词与预设（自动跳过 0 bytes 与 .crswap，隔离 _私密区）
python 工具/flex_demand_coach.py extract-outfits 可爱项目-备份适配包.zip

# 2. 按名称或关键词检索服装预设
python 工具/flex_demand_coach.py search-outfits "女仆"
python 工具/flex_demand_coach.py list-outfits --query "JK"

# 3. 直接按预设 ID 或关键词在出图/拆解中使用
python 工具/flex_demand_coach.py coach --character char-lan --outfit "女仆" --demand "优雅提裙站姿"
```

> 在桌面端 **「1. 工作台」** 可通过 **「服装检索」** 实时关键词筛选；在 **「3. 角色档案 & 私密外貌词」→「服装预设库」** 可一键导入 `.zip` 或扫描《可爱》目录，并默认将 `_私密区` 服装隔离管理。

---

## 5. 给 AI 添加错题、好动作与选用服装预设

请直接查看或让你的 AI 阅读：[`工具/AI使用指南_添加错题与好动作.md`](./AI使用指南_添加错题与好动作.md)。

