# NL2SQL Agent 系统架构图

## 绘图工具选择

本项目选用 Mermaid 作为架构图工具，原因如下：

- 文本化存储，适合和课程项目代码一起纳入版本管理
- 修改成本低，后续迭代模块时不需要重画图片
- 可以直接嵌入 Markdown，便于写报告和答辩材料
- 对当前这种分层架构和流程闭环表达非常合适

## 系统架构图

```mermaid
flowchart LR
    user[用户]
    ui[浏览器界面<br/>HTML、CSS、JavaScript]

    subgraph app[应用编排层]
        orchestrator[Agent Orchestrator<br/>查询流程编排]
    end

    subgraph core[核心能力层]
        analyzer[AI Analysis Agent<br/>问题理解]
        retriever[Schema Retriever<br/>Schema 检索与裁剪]
        mapper[AI Semantic Thinking Agent<br/>业务语义澄清]
        builder[Prompt Builder<br/>上下文构造]
        generator[AI SQL Generation Agent<br/>SQL 生成]
        validator[SQL Validator<br/>AST 与安全校验]
        executor[SQL Executor<br/>查询执行]
        explainer[AI Answer Agent<br/>结果解释]
    end

    subgraph data[数据与知识层]
        db[(SQLite Database)]
        metadata[(Schema Metadata<br/>表字段注释/别名)]
        semantic[(Semantic Layer<br/>指标/维度/同义词)]
        examples[(Few-shot Examples<br/>问答样例库)]
    end

    subgraph model[模型与外部服务]
        llm[LLM Adapter<br/>统一模型接口]
    end

    user --> ui
    ui --> orchestrator
    orchestrator --> analyzer
    analyzer <--> llm
    analyzer --> retriever
    analyzer --> mapper
    mapper <--> llm
    retriever --> metadata
    mapper --> semantic
    retriever --> builder
    mapper --> builder
    builder --> examples
    builder --> generator
    generator <--> llm
    generator --> validator
    validator -->|通过| executor
    executor --> db
    db --> executor
    executor --> explainer
    explainer <--> llm
    explainer --> orchestrator
    orchestrator --> ui
```

## 图中重点说明

### 1. 分阶段生成并校验 SQL

对话流程通过模型完成问题分析、语义澄清、SQL 生成和结果解释，并由确定性组件完成 schema 检索、语句校验及 SQLite 执行：

- AI 问题分析
- schema 检索
- AI 语义澄清
- prompt 构造
- AI SQL 生成
- SQL 校验与执行

当前校验失败会返回诊断信息并终止执行；自动修复能力暂未接入主流程。

### 2. 执行与确认

SQLite 执行器运行通过校验的单条 SQL。DDL 操作在界面确认后执行；复合任务会先展示计划，再按步骤顺序执行，失败时停止后续步骤。

### 3. 数据层包含业务上下文

除了数据库本身，系统还依赖：

- Schema Metadata
- Semantic Layer
- Few-shot Examples

这三部分为各 AI 阶段提供数据库结构、业务术语和示例上下文。

### 4. 扩展边界

当前主执行路径使用 SQLite。Conversation persistence、日志指标和自动 SQL 修复尚未接入主流程，不在图中作为现有能力展示。

这张图体现了：

- 分层架构
- 核心模块
- 数据流向
- DDL 确认与复合任务的执行边界

适合用于项目介绍和答辩材料。