# XIndex — 本地 PPT 参考索引

对本地 PPTX 文件建立多层索引，在写文档时快速找到可参考的幻灯片及其页码。支持关键词、语义（中英双语）、图像理解三种检索路径，与 VS Code Copilot Agent 深度集成。

---

## 功能概览

| 功能 | 说明 |
|---|---|
| 文本抽取 | 标题（3× 权重）、正文、表格、SmartArt、图表标签、Speaker Notes |
| 结构信号 | 每页 `shape_count`、`has_picture`、`has_graphic_frame`，用于识别复杂页 |
| 关键词检索 | TF-IDF，标题词加权，支持中英文 |
| 语义检索 | 多语言向量模型（`paraphrase-multilingual-MiniLM-L12-v2`，384 维），支持中文查英文 |
| 混合检索 | `0.4 × 关键词分 + 0.6 × 语义分`，无向量时自动降级为关键词 |
| Vision 图像理解 | 两阶段策略：启发式分类器先筛复杂页，再调用 GitHub Models gpt-4o 生成双语视觉摘要 |
| 增量索引 | 基于文件 mtime 只重新处理变更文件 |
| Copilot Agent | 注册为 VS Code 自定义 Agent，可直接在 Chat 中调用 |

---

## 环境准备

### 1. Python 版本

推荐 Python 3.12（sentence-transformers 在 3.14 上有兼容问题）。

```bash
# macOS via Homebrew
brew install python@3.12
python3.12 -m venv .venv
source .venv/bin/activate
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

Vision 模式需要额外安装（可选）：

```bash
pip install openai Pillow
brew install --cask libreoffice   # 渲染 PPTX 为 PDF
brew install poppler              # PDF 转每页 PNG（pdftoppm）
```

### 3. 配置 GitHub Token（Vision 必须）

Vision 图像理解通过 GitHub Models API（gpt-4o）实现，需要有 `models` 读取权限的 GitHub PAT。

```bash
cp .env.example .env
# 编辑 .env，填入你的 PAT
```

`.env` 文件内容：

```
GITHUB_TOKEN=ghp_xxxxxx
```

> `.env` 已写入 `.gitignore`，不会被提交。

---

## 快速上手

### 基础用法：建立文本索引 + 语义向量

```bash
# 全量构建（首次使用）
python -m tools.cli build /path/to/pptx --embed

# 增量更新（只处理新增/修改的文件）
python -m tools.cli build /path/to/pptx --incremental --embed
```

### 加入 Vision 图像理解

```bash
python -m tools.cli build /path/to/pptx --incremental --vision --embed
```

执行过程：
1. 全量或增量抽取文本内容
2. 筛选复杂页（`shape_count >= 20` 且启发式分类得分 `>= 0.3`）
3. 对复杂页渲染为 PNG，调用 gpt-4o 生成中英文双语视觉摘要
4. 写回索引，重建语义向量

### 搜索

```bash
# 默认混合检索
python -m tools.cli search "SRE 故障排查场景"

# 仅关键词检索
python -m tools.cli search "incident investigation" --mode keyword

# 仅语义检索（支持中文查英文）
python -m tools.cli search "定价策略" --mode semantic

# 返回更多结果
python -m tools.cli search "数据治理" --top-k 20

# 输出 JSON（适合脚本/Agent 调用）
python -m tools.cli search "customer journey" --json --top-k 10
```

---

## CLI 使用详解

### 命令总览

| 子命令 | 用途 | 最小用法 |
|---|---|---|
| `build` | 扫描目录、建立/更新索引，可选生成向量和视觉描述 | `python -m tools.cli build <dir>` |
| `search` | 对已建索引执行关键词/语义/混合检索 | `python -m tools.cli search "查询词"` |

---

### `build` — 建立索引

```
python -m tools.cli build <source_dir> [选项]
```

#### 位置参数

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source_dir` | 路径 | ✅ | 要递归扫描的 PPTX 文件根目录 |

#### 索引模式（互斥）

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `--full` | flag | ✅ 默认 | 清空后全量重建，适合首次运行或需要彻底刷新时 |
| `--incremental` | flag | — | 仅处理新增/修改（mtime 变化）的文件，速度快 |

#### 语义向量

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `--embed` | flag | — | 生成/更新语义向量文件，启用 `semantic` / `hybrid` 检索模式所必须 |
| `--vectors` | 路径 | `.xindex/ppt_vectors.npy` | 向量矩阵文件保存位置 |
| `--vector-meta` | 路径 | `.xindex/ppt_vector_meta.json` | 向量元数据（doc_id 列表）保存位置 |

#### Vision 图像理解

| 参数 | 类型 | 默认 | 约束 | 说明 |
|---|---|---|---|---|
| `--vision` | flag | — | 需要 GITHUB_TOKEN、LibreOffice、pdftoppm | 启用两阶段 Vision 管线，对复杂页生成中英双语视觉摘要 |
| `--vision-shape-threshold` | int | `20` | `0` = 不过滤 | Stage-0：形状数 ≥ 该值才进入 Vision 候选 |
| `--vision-classifier-threshold` | float | `0.3` | `[0.0, 1.0]`，`0.0` = 关闭 | Stage-1：启发式复杂度得分 ≥ 此值才渲染并调用模型 |
| `--vision-max-image-size` | int | `768` | 单位：像素，越小越省 token | 发送给 gpt-4o 的图片最大边长（宽/高取较大值缩放） |

#### 索引文件

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `--index` | 路径 | `.xindex/ppt_index.json` | JSON 索引文件（关键词 + manifest）保存位置 |

#### 典型用法对照

| 场景 | 命令 |
|---|---|
| 首次全量建索引，含语义向量 | `build <dir> --embed` |
| 只更新新增文件 | `build <dir> --incremental --embed` |
| 全量 + Vision（省 token 配置） | `build <dir> --embed --vision --vision-shape-threshold 30 --vision-classifier-threshold 0.5` |
| 全量 + Vision（对所有页识别） | `build <dir> --embed --vision --vision-shape-threshold 0 --vision-classifier-threshold 0.0` |
| 降低图片分辨率以省 token | `build <dir> --vision --vision-max-image-size 512` |

---

### `search` — 检索索引

```
python -m tools.cli search "<query>" [选项]
```

#### 位置参数

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | 字符串 | ✅ | 搜索词，支持中文、英文及混合；建议加引号 |

#### 检索控制

| 参数 | 类型 | 默认 | 可选值 | 说明 |
|---|---|---|---|---|
| `--mode` | 枚举 | `hybrid` | `hybrid` / `keyword` / `semantic` | `hybrid` 自动加权融合关键词和语义分，无向量时自动降级为 `keyword` |
| `--top-k` | int | `8` | 正整数 | 返回最多 N 条结果 |

#### 输出控制

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `--json` | flag | — | 以 JSON 数组格式输出，每条含 `score`、`file_path`、`slide_number`、`title`、`snippet`、`doc_id` |

#### 路径覆盖（一般无需修改）

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `--index` | 路径 | `.xindex/ppt_index.json` | 关键词索引文件 |
| `--vectors` | 路径 | `.xindex/ppt_vectors.npy` | 语义向量文件 |
| `--vector-meta` | 路径 | `.xindex/ppt_vector_meta.json` | 向量元数据文件 |

#### 检索模式说明

| 模式 | 算法 | 适用场景 |
|---|---|---|
| `hybrid` | `0.4 × TF-IDF_norm + 0.6 × cosine_norm` | 默认推荐，精确词 + 语义泛化兼顾 |
| `keyword` | TF-IDF，标题 3× 权重 | 需要精确匹配特定术语；无向量文件时的降级模式 |
| `semantic` | 多语言余弦相似度（384 维） | 中文查英文内容；问题式查询；近义词场景 |

#### `--json` 输出结构示例

```json
[
  {
    "score": 0.7832,
    "file_path": "AI_SRE_Agent_产品介绍.pptx",
    "slide_number": 7,
    "title": "典型应用场景",
    "snippet": "...SRE 故障排查 智能根因分析 告警降噪...",
    "doc_id": "AI_SRE_Agent_产品介绍.pptx#slide-7"
  }
]
```

#### 典型查询示例

```bash
# 中文语义检索
python -m tools.cli search "数据治理" --mode semantic --top-k 10

# 英文关键词精确匹配
python -m tools.cli search "incident management" --mode keyword

# 混合检索 + JSON 输出（适合脚本处理）
python -m tools.cli search "SRE 故障排查场景" --json --top-k 15

# 增大召回范围
python -m tools.cli search "定价策略" --mode hybrid --top-k 30
```

---

## Vision 两阶段策略说明

Vision 图像理解默认按**两阶段**运行，以降低 API 调用成本：

```
全部 Slide
    │
    ▼ Stage 0：形状数过滤（shape_count >= 20）
    │
    ▼ Stage 1：启发式复杂度评分（score >= 0.3）
              has_picture   +0.45
              has_graphic_frame +0.35
              shape_count >= 30 +0.25
              shape_count >= 20 +0.15
              纯文本长页        -0.25
    │
    ▼ Stage 2：渲染为 PNG → gpt-4o 生成双语视觉摘要
              写入 SlideDoc.visual_summary
```

**调整策略示例：**

```bash
# 更严格：只有形状 >= 30 且分数 >= 0.5 的页才做 Vision（更省 token）
python -m tools.cli build /path --vision --vision-shape-threshold 30 --vision-classifier-threshold 0.5

# 全量识别所有页（质量优先，忽略分类器）
python -m tools.cli build /path --vision --vision-shape-threshold 0 --vision-classifier-threshold 0.0

# 降低图片分辨率（512px，大幅减少单次 token 用量）
python -m tools.cli build /path --vision --vision-max-image-size 512
```

---

## 索引字段说明

每个 Slide 在索引中存储以下字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `doc_id` | str | 唯一标识，格式 `文件名.pptx#slide-N` |
| `file_path` | str | 相对于 source_dir 的路径 |
| `slide_number` | int | 页码（从 1 开始） |
| `shape_count` | int | 该页形状（文本框/图片/图表等）数量 |
| `has_picture` | bool | 是否包含嵌入图片 `<p:pic>` |
| `has_graphic_frame` | bool | 是否包含图表/SmartArt/表格容器 |
| `title` | str | 标题占位符文字 |
| `body` | str | 正文 + 表格 + SmartArt + 图表标签 |
| `notes` | str | Speaker Notes |
| `visual_summary` | str | Vision LLM 生成的中英文双语视觉摘要（需 `--vision`） |
| `token_freq` | dict | TF-IDF 所用的词频字典（标题词 3× 权重） |

---

## 项目结构

```
XIndex/
├── tools/
│   ├── extractor.py       # PPTX 内容抽取 + Vision 两阶段识别
│   ├── indexer.py         # 关键词索引构建/增量更新/TF-IDF 搜索
│   ├── embedder.py        # 语义向量生成 + 余弦相似度搜索
│   └── cli.py             # 统一 CLI 入口
├── .github/
│   ├── agents/
│   │   └── ppt-reference-indexer.agent.md   # Copilot Agent 注册
│   └── chatmodes/
│       └── ppt-reference-indexer.chatmode.md
├── .xindex/               # 生成的索引文件（gitignored）
│   ├── ppt_index.json     # 关键词索引 + 文件 manifest
│   ├── ppt_vectors.npy    # 语义向量矩阵 [N × 384, float32]
│   └── ppt_vector_meta.json
├── .env                   # 本地配置（gitignored）
├── .env.example           # 配置模板
└── requirements.txt
```

---

## 在 VS Code Copilot 中使用

在 VS Code Chat 面板中选择 **ppt-reference-indexer** Agent，可以直接用自然语言调用：

> 帮我找关于"数据治理"的幻灯片  
> 搜索 ITAM 相关的最佳实践页面  
> 找一下 SRE 故障排查流程相关的 PPT 和页码

Agent 内部会调用 `tools.cli search` 并返回对应文件名和页码。

---

## 常见问题

**Q: 搜索时提示 "No embedding vectors found"**  
A: 需要先执行 `build --embed` 生成语义向量。

**Q: Vision 报错 "GITHUB_TOKEN not set"**  
A: 在项目根目录创建 `.env` 文件（参考 `.env.example`），填入有 `models` 读取权限的 GitHub PAT。

**Q: Vision 报错 "models permission is required"**  
A: 当前 token 没有 GitHub Models 权限。需要在 [github.com/settings/tokens](https://github.com/settings/tokens) 创建 Fine-grained PAT，并在 Account permissions 中开启 **Models → Read**。

**Q: LibreOffice 渲染超时**  
A: 默认超时 60 秒，超时的文件会自动跳过并继续处理其他文件，不会中断整个任务。大文件（57 页以上）可能需要更长时间，可以考虑把 PPT 拆分成更小的文件。

**Q: Python 3.14 下 `sentence-transformers` 挂起**  
A: 该库目前不兼容 Python 3.14，请使用 Python 3.12。
