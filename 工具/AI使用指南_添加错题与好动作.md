# AI 使用指南：如何规范添加「错题 (Mistake)」与「好动作 (Good Pose)」

> **本文档专门写给协作 AI 与用户本人**：告诉 AI 什么时候该记、用什么命令/格式记、字段怎么填，以及哪些规则绝对不能碰。

---

## 一、AI 必须先记住的三条边界

1. **禁止碰的底线**（不可修改、不可跳过）：
   - 底模/CLIP/VAE：`anima-base-v1.0.safetensors` / `qwen_3_06b_base.safetensors (stable_diffusion)` / `qwen_image_vae.safetensors`
   - 三 LoRA 串联：`aki_style.safetensors (1.30/1.30)` → `anima_chenbin_v4_walkingmeat.safetensors (0.55/0.60)` → `anima_guizhencao-000050V.safetensors (0.90/0.80)`
   - 采样与画幅：`steps=36, cfg=5.5, er_sde, simple, denoise=1.0, 768×1024`
   - **内置体型段严格禁看/隔离**：严禁读取、打印、增删或拼接四角色共用的内置体型参数；正负向及私密外貌词禁止新增体型、骨架、身高、胸围、年龄词。
   - **四角色外貌防串词**：`char-lan`、`char-yi`（`blunt bangs` 为合法例外）、`char-mari`、`char-hoshino` 各自特征严禁互串。
2. **允许 AI 自由发挥的部分**：
   - 「姿态与情绪层」里的构图、半身/特写、坐姿与腿部空间关系 **允许 AI 自由写**，不要写死模板，也不要当成硬性报错。
3. **什么该记进记忆库**：
   - **犯错经验（`mistake`）**：某类词单独写容易画崩/长多手/姿势拧巴（**柔性参考提醒**），或某个角色不能出现的专属禁忌词（**如 `global` 分类下的角色禁词会触发硬性拦截**）。
   - **好动作经验（`good_pose`）**：实际出图稳定、自然有立体感、可复用的动作片段（**供后续拆解直接参考命中**）。

---

## 二、方式 A（推荐给 AI）：用命令行一条指令添加

AI 在终端执行 `python 工具/flex_demand_coach.py ...` 即可安全追加并自动分配编号（`M007`、`G008`...），**绝不会破坏现有数据格式**。

### 1. 添加错题（`add-mistake`）

#### 场景 1：某个动作词容易画崩，需要搭配词才能稳（柔性参考，不阻断出图）
```bash
python 工具/flex_demand_coach.py add-mistake --character "*" --category "limbs_spatial" --triggers "kneeling, sitting on heels" --companions "feet visible, knees apart slightly, weight resting on calves" --fix "跪坐时补充小腿与脚背受力关系（如 knees apart slightly, weight resting on calves），避免小腿被吞掉。" --reason "孤立写 kneeling 常导致膝盖以下结构融合或比例失真。" --bad-example "kneeling on bed" --good-example "kneeling on bed, knees apart slightly, weight resting on calves, skirt draped over thighs"
```

#### 场景 2：两个词同时写会打架（互斥组合提醒）
```bash
python 工具/flex_demand_coach.py add-mistake --character "*" --category "head_and_gaze" --triggers "looking away, eye contact" --conflict-pair "looking away, eye contact" --fix "二选一：要么用 looking at viewer，要么用 looking away / looking to the side。" --reason "同时出现看镜头与移开视线会导致瞳孔朝向撕裂。"
```

#### 场景 3：某个角色的硬性禁词（想让系统在出图前硬性拦截）
> 规则提示：当 `--character` 为具体角色（如 `char-lan`）且 `--category` 为 `global`（或包含 `pocket`），审计时会直接**硬性拦截 (`ERROR`)**；当 `--category` 为五个姿态维度时，仅作为**柔性提醒 (`WARN`)**。

```bash
python 工具/flex_demand_coach.py add-mistake --character "char-lan" --category "global" --triggers "hairpin, hair clip" --fix "蓝（char-lan）头饰只保留 black hair ribbon，移除多余发夹词。" --reason "历史出图加 hairpin 容易把低双马尾发带替换掉。"
```

---

### 2. 添加好动作（`add-good`）

```bash
python 工具/flex_demand_coach.py add-good --character "*" --category "torso_and_support" --keywords "侧坐, 抱膝, 放松, side sitting, hug knees" --tags "sitting sideways, one knee drawn up, arms loosely hugging knee, relaxed shoulders, natural head tilt" --note "侧坐单膝微抬配轻抱膝盖，肩线自然不僵硬。"
```

如果是某个角色专属的招牌神态或小动作，把 `--character "*"` 改成 `"char-lan"` / `"char-yi"` / `"char-mari"` / `"char-hoshino"` 即可：
```bash
python 工具/flex_demand_coach.py add-good --character "char-yi" --category "head_and_gaze" --keywords "伊, 俏皮, 歪头, wink, playful" --tags "playful head tilt, bright cheerful smile, slight wink, hand near cheek" --note "适合伊（Ibuki）的俏皮神态组合。"
```

---

### 3. `--category` 允许的分类值

| 分类值 | 含义 | 适用 `add-mistake` | 适用 `add-good` |
| :--- | :--- | :---: | :---: |
| `framing_and_posture` | 镜头、景别与大姿态 | ✅（柔性提醒） | ✅ |
| `torso_and_support` | 躯干朝向、重心与支撑 | ✅（柔性提醒） | ✅ |
| `head_and_gaze` | 头部角度、视线与表情 | ✅（柔性提醒） | ✅ |
| `limbs_spatial` | 手脚、膝盖、裙摆空间关系 | ✅（柔性提醒） | ✅ |
| `lighting_and_atmosphere` | 光影、材质阴影与氛围 | ✅（柔性提醒） | ✅ |
| `global` | 全局或角色硬性禁词 | ✅（特定角色下硬拦截） | ❌ |

---

## 三、方式 B：直接编辑 / 导入 `flex_memory_bank.jsonl`

`flex_memory_bank.jsonl` 是 UTF-8 编码的 **JSON Lines** 文件（**每行一条完整 JSON 对象，不能换行拆开**）。

### 错题（`mistake`）JSON 模板
```json
{"id": "M007", "kind": "mistake", "character": "*", "category": "limbs_spatial", "triggers": ["crossed legs"], "require_any_companion": ["one leg over the other", "ankle resting", "skirt folds"], "fix": "写翘腿时补充上下腿压叠关系与裙摆褶皱，避免左右腿穿模。", "reason": "单写 crossed legs 容易出现三条腿或膝盖穿模。", "bad_example": "sitting, crossed legs", "good_example": "sitting on chair, crossed legs, one leg draped naturally over the other, neat skirt folds"}
```

### 好动作（`good_pose`）JSON 模板
```json
{"id": "G008", "kind": "good_pose", "character": "*", "category": "limbs_spatial", "keywords": ["盘腿", "床", "cross-legged"], "tags": ["sitting cross-legged on bed", "hands resting on ankles", "relaxed posture", "soft bedsheet folds"], "note": "盘腿坐床的自然重心写法，双手放脚踝附近避免悬空。"}
```

### 批量导入旧文件（自动去重 + 自动避让冲突 ID）
```bash
python 工具/flex_demand_coach.py import-memory 你的旧记忆文件路径.jsonl
```
（支持 `.jsonl` 和 `.json`，也可在桌面端 **「2. 记忆库」→「导入旧记忆文件」** 按钮直接导入。）

---

## 四、添加后如何立刻验证生效

1. **查看刚刚写入的记录**：
   ```bash
   python 工具/flex_demand_coach.py list-memory --query "关键词或编号"
   ```
2. **用 `audit` 实测一条包含该词的提示词**：
   ```bash
   python 工具/flex_demand_coach.py audit --character char-lan --pose "你的测试姿态词"
   ```
3. **在桌面端查看**：打开桌面端切换到 **「2. 记忆库 · 人话卡片浏览」**，点击 **「🔄 检索 / 刷新」** 即可看到可读卡片；如要核对原始字段，点击卡片右上角 **「展开原始 JSON ▾」**。

---

## 五、如何让 AI 检索与选用《可爱》沉淀的服装预设

工具已内置并支持从 `可爱项目-备份适配包.zip`（或本地《可爱》目录）沉淀服装预设到 `outfit_presets.json`（常规公共库）与 `private_outfit_presets.json`（`合集/_私密区` 隔离库），**且所有服装词均经过体型/年龄词与内置 `bodyType` 严格隔离过滤**。

### 1. 常用服装检索与导入命令
```bash
# 提取/更新备份包中的服装词与预设（自动跳过 0 bytes 空文件与 .crswap 临时文件）
python 工具/flex_demand_coach.py extract-outfits 可爱项目-备份适配包.zip

# 按名称或关键词检索公共服装预设
python 工具/flex_demand_coach.py search-outfits "女仆"
python 工具/flex_demand_coach.py list-outfits --query "水手"

# 仅当明确需要查看或使用 合集/_私密区 隔离服装时，才显式加 --include-private / --include-private-outfits
python 工具/flex_demand_coach.py search-outfits "关键词" --include-private

# 直接在 coach / audit / generate 中按 ID 或中文关键词指定服装
python 工具/flex_demand_coach.py coach --character char-yi --outfit "露肩粉毛衣" --demand "坐在床边微笑看着镜头"
```

### 2. 已沉淀的 56+ 核心服装分类速查（AI 可直接按 ID 或关键词选用）
- **校园 / 校服背带与开衫**：`outfit-doc-pinafore`（文档标准校服背带裙）、`outfit-school-gray-cardigan`（深灰开衫）、`outfit-school-beige-cardigan`（米色开衫）、`outfit-school-blue-sweater`（浅蓝小熊麻花毛衣）、`outfit-school-gray-pinafore`（灰背带裙）
- **JK / JS / 幼儿园制服**：`outfit-jk-sailor-short`、`outfit-jk-gray-cardigan`（盖手萌袖）、`outfit-jk-blazer-plaid`、`outfit-jk-sailor-long-black`、`outfit-jk-sailor-summer-light`、`outfit-jk-camel-sweater-vest`、`outfit-jk-cream-blazer`、`outfit-jk-loose-socks-gal`、`outfit-js-randoseru-cardigan`、`outfit-js-sailor-dress`、`outfit-js-suspender-skirt`、`outfit-js-winter-cape`、`outfit-jp-kindergarten-blue`、`outfit-jp-kindergarten-pink`、`outfit-jp-kindergarten-check`
- **女仆 / 洛丽塔 / 舞台 / 节日**：`outfit-maid-classic`（经典黑白女仆）、`outfit-frilled-maid-apron`（荷叶边女仆围裙）、`outfit-strawberry-lolita`、`outfit-gothic-lolita`、`outfit-sweet-tea-party`、`outfit-starry-tea-dress`、`outfit-idol-stage`、`outfit-nurse-cute`、`outfit-witch-halloween`
- **日常 / 居家 / 露肩 / 卫衣**：`softgirl_sailor`（默认宽松水手服）、`outfit-off-shoulder-black-sweater`、`outfit-off-shoulder-pink-sweater`、`outfit-white-shirt-black-cardigan`、`outfit-gray-tshirt-camisole`、`outfit-black-sweatshirt`、`outfit-autumn-trench-red-scarf`、`outfit-black-hoodie-street`、`outfit-pink-offshoulder-dress`、`outfit-bat-pajamas`、`outfit-bunny-hoodie`、`outfit-oversized-hoodie`、`outfit-pastel-cardigan-beret`
- **和风 / 社团 / 泳装 / 雨衣**：`outfit-peach-yukata`、`outfit-miko-shrine`、`outfit-jp-kyudo-hakama`、`outfit-jp-taisho-roman`、`outfit-jp-summer-festival-jinbei`、`outfit-swimsuit-blue-onepiece`、`outfit-swimsuit-pink-frill`、`outfit-yellow-raincoat`、`outfit-gym-bloomers`、`outfit-sporty-tracksuit`
- **合集卡片额外提取**：扫描 `可爱项目-备份适配包.zip` 还会自动沉淀 `合集/` 中的独特变体（如 `card-outfit-final-out-00830` 白蕾丝连衣裙+蓝外套、`card-outfit-final-out-00831` 浅蓝吊带连衣裙、`card-outfit-final-out-00567` 粉红露肩粗针织毛衣、`card-outfit-final-out-00064-00001` 浅蓝毛衣+白荷叶睡裙等）。

---

## 六、附：直接发给你的 AI 的工作指令（可复制使用）

你可以把下面这段话直接发给你的 AI 助手：

> 请先阅读仓库里的 `工具/README.md` 和 `工具/AI使用指南_添加错题与好动作.md`。  
> 以后我们每次复盘出图问题、总结好动作或换穿服装时：  
> 1. **不要改动**底模、三 LoRA 顺序与权重（尤其是 chenbin 必须是 `0.55`）、采样参数（`36 / 5.5 / er_sde / simple / 768×1024`）以及内置体型隔离规则；  
> 2. 姿态与情绪层允许你自由写，不需要死卡构图/半身/坐姿写法；  
> 3. 如果某个写法容易画崩，请用 `python 工具/flex_demand_coach.py add-mistake ...` 录入错题本（写清楚 `triggers`、`fix`、`reason` 和正反例）；  
> 4. 如果某个动作片段效果很好，请用 `python 工具/flex_demand_coach.py add-good ...` 录入好动作库（写清楚中英文 `keywords`、`tags` 和 `note`）；  
> 5. 需要换衣服时，优先用 `python 工具/flex_demand_coach.py search-outfits "关键词"` 查找已沉淀的服装预设，并在 `coach` / `generate` 中通过 `--outfit` 选用（默认不读取 `_私密区`）；  
> 6. 录入后执行 `list-memory` 或 `audit` 确认已生效。

