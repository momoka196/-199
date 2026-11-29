# 需求：备份功能适配「可爱」PromptStudio 项目

## 背景
199（DP Coach Studio）现有备份功能只覆盖自身记忆库/配置。需新增一类可备份目标：`可爱` PromptStudio（Vite + React + TypeScript 项目）。
样例产出包：`D:\可爱项目-备份适配包.zip`（378 文件、1.16MB，已剔除图片）。

## 目标
备份功能能识别并打包「可爱」项目，产出一个可还原的压缩包。

## 要备份
- `src/data/presets.ts` —— 预设源（核心数据）
- `metadata.json`、`package.json`、`package-lock.json`、`index.html`、`vite.config.ts`、`tsconfig.json`
- AI 文档：`给AI的项目说明.md`、`预设全表.md`、`README-AI.md`、`README.md`、`四角色外貌与体型.md`、`CHANGELOG-2026-11-27.md`
- `合集/` 下 `*.json`：角色卡 `*.card.json`、工作流 `*.workflow.json`、同步索引 `.chibiprompt-sync-index.json`
- `public/` 下非图片资源

## 不要备份
- 所有图片：png / jpg / jpeg / gif / webp / bmp / ico / tif / tiff / psd / exr（样例包已剔除 202 张，156MB → 1.16MB）
- `node_modules/`
- `.git/`

## 验收标准
1. 对 `D:\QQ大肥鱼\可爱` 执行备份，产出 zip 文件数与样例包一致（378）
2. zip 内不含任何上述图片后缀、不含 `node_modules/`、不含 `.git/`
3. 解压后 `src/data/presets.ts` 完整可读
4. 备份过程不修改源项目任何文件

## 参照
样例包 `D:\可爱项目-备份适配包.zip` 即期望产出的基准，可先对比结构差异。