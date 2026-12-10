# NL2SQL Agent

一个面向课程项目和本地演示的 NL2SQL 系统，通过浏览器提供自然语言查询、数据写入、数据库结构修改、多数据库切换和复合任务执行。

## 核心功能

- 自然语言 → SQL，自动识别意图，智能选择查询/插入/更新/删除/建表/改表
- 复合任务：一句自然语言完成多步操作（如"建表→插入数据→查询"），自动分解并顺序执行
- 图片 OCR：上传或粘贴截图，自动提取文字和表格信息并提交问题
- 多数据库切换：Chinook 默认库 + 本地上传 + 新建空白库
- 库表结构摘要 & 浏览表数据
- 执行结果反馈：成功/失败带彩色状态徽章，失败时 LLM 生成中文解释
- DeepSeek 风格的可收起左侧导航，提供对话记录、数据库资源管理和帮助三个页面

## 快速开始

### 1. 创建并激活虚拟环境

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### 2. 安装依赖

```powershell
python -m pip install -e ".[dev]"
```

采用可编辑安装，源码修改直接生效。请保留完整项目目录，应用通过源码位置定位根目录下的 `data` 数据。仅运行应用时可使用 `python -m pip install -e .`。

### 3. 安装 Tesseract OCR（图片识别需要）

下载安装 [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki)，勾选中文语言包。安装后重启终端。

### 4. 启动

```powershell
python -m nl2sql_agent.app.main
```

在浏览器打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)。应用绑定本机地址，可通过 `--port` 指定端口。Flask 同时提供 HTTP 接口和静态页面，浏览器直接加载 HTML、CSS 和 JavaScript。

### 5. 使用界面

主页默认显示对话界面，左侧为收起的图标导航。点击顶部菜单按钮可展开页面名称。

- **对话记录**：查看对话、输入问题和下载结果。输入框内左下方提供等大的模式选择和图片上传入口。图片上传后自动识别并发送。
- **数据库资源管理**：选择、上传、新建和删除数据库，刷新数据库列表，浏览库表结构、表数据及最近一次任务的执行详情。
- **帮助**：查看使用说明、模式说明、提问示例、模型配置和 OCR 安装引导。

左侧导航固定在窗口中，右侧页面在独立内容区内滚动。

## 常用命令

```powershell
# 运行全部测试
python -m pytest

# 运行流水线测试
python -m pytest tests\test_sql_pipeline.py tests\test_operation_modes.py

# 生成 Chinook metadata
python scripts\generate_metadata.py

# 创建演示数据库
python scripts\create_sample_dbs.py
python scripts\create_library_demo_db.py
```

## API 配置

在 **帮助 → API 配置** 中填写 API Key、HTTPS 服务地址和模型名称，点击 **应用 API 配置** 后，后续请求统一使用该模型。系统在每轮对话前检查 API 连通性，同一会话五分钟内复用成功结果。支持 OpenAI 兼容的 Chat Completions 接口。例如，DashScope 的服务地址为 `https://dashscope.aliyuncs.com/compatible-mode/v1`，模型名称按服务商控制台填写。

对话流程要求 API 配置有效。分析、语义理解、SQL 生成、任务规划和结果说明均由 AI 完成；API 调用失败或返回格式无效时，界面显示对应阶段、错误类型和原因。API Key 使用密码框输入，保存在服务器内存中；点击 **清除 API 配置** 后，重新配置 API 才能继续对话。服务重启或会话闲置 8 小时后，需要重新填写。

请使用可信服务地址。密钥、用户问题及相关数据库上下文由应用服务器发送给所选服务商；远程访问应使用 HTTPS，并信任应用运营方。公开仓库与公开部署是两件事，面向公网部署还需要访问控制与网络出口限制。

发布前检查 Git 当前内容及历史中的凭据。通过服务商控制台撤销过期或曾暴露的密钥，再通过帮助页输入新密钥。

### 脚本环境变量

直接调用 `get_settings()` 的脚本和集成代码支持以下环境变量。网页使用帮助页保存的会话配置。

| 变量 | 说明 |
|---|---|
| `NL2SQL_API_KEY` / `OPENAI_API_KEY` / `DASHSCOPE_API_KEY` | LLM API 密钥（优先级从高到低） |
| `NL2SQL_BASE_URL` / `OPENAI_BASE_URL` | LLM 接口地址 |
| `NL2SQL_MODEL` / `OPENAI_MODEL` | 默认模型 |
| `NL2SQL_ANALYSIS_MODEL` | 分析阶段模型 |
| `NL2SQL_THINKING_MODEL` | 语义思考阶段模型 |
| `NL2SQL_GENERATION_MODEL` | SQL 生成阶段模型 |
| `NL2SQL_ANSWER_MODEL` | 回答阶段模型 |

脚本使用 DashScope 时，可设置 `DASHSCOPE_API_KEY`，服务地址和默认模型随之选择。

## 项目架构

### 流水线

1. **Analysis** — 意图分类、关键词提取
2. **Analysis gate** — unsupported/irrelevant 提前终止
3. **Semantic thinking** — 解析模糊词（"热门"、"经典"）
4. **SQL generation** — AI 根据 schema、检索结果和示例生成 SQL
5. **Validation** — sqlglot 解析 + 操作模式校验
6. **DDL confirmation** — 修改表结构前二次确认（单任务）或计划确认（复合任务）
7. **Execution** — SQLite 执行
8. **Answer** — AI 解释查询结果或 SQL 执行错误

### 复合任务

LLM 判断请求是否需要多步骤，自动分解为子任务并顺序执行。支持混合 DDL + DML。任一子任务失败立即停止。执行后自动刷新表结构摘要。

### 图片 OCR

在对话框上传、拖入或粘贴截图。Tesseract 对灰度化、放大和对比度增强后的图片提取文字，再将识别结果交给 SQL 流水线。

### 智能模式

不再手动切换 DML/DDL。系统自动根据用户请求选择 SQL 类型（SELECT / INSERT / UPDATE / DELETE / CREATE / ALTER / DROP），DDL 操作执行前需确认。

### 目录

项目采用 Python `src` 布局，通过可编辑安装统一解析应用、脚本和测试的导入。请在项目根目录执行上述命令。

```text
NL2SQL-Agent/
├── pyproject.toml          # 包构建、开发依赖和测试配置
├── requirements.txt        # 运行依赖，供包配置读取
├── README.md
├── src/
│   └── nl2sql_agent/
│       ├── app/            # Flask 接口、会话配置和流水线编排
│       │   └── static/     # HTML、CSS 和 JavaScript
│       ├── core/           # 分析、生成、校验、执行和检索
│       └── paths.py        # 项目根目录和数据目录定位
├── data/
│   ├── raw/                # 原始数据库和建表 SQL
│   ├── processed/          # 元数据、语义层和查询示例
│   ├── local_dbs/          # 本地演示及用户数据库
│   └── evals/              # 检索评估数据
├── scripts/                # 数据准备、资产构建和评估脚本
├── tests/                  # 自动化测试
└── docs/
    └── system_architecture.md
```

系统结构见[架构图](docs/system_architecture.md)。AI 提示词放在 `docs/prompts/`，汇报稿件和中间文件放在 `docs/reporting/`，汇报专用脚本放在 `scripts/reporting/`。这些目录由 Git 忽略，文件保留在本地。
