# HilarScan

面向 Python 项目的许可证检查工具。扫描项目代码，识别项目许可证和外部依赖，
追溯 Hugging Face 模型的基础模型与训练数据集，输出 JSON 格式的检查报告。

## 功能

| 功能 | 说明 |
| --- | --- |
| 项目扫描 | 递归分析 `.py` 文件，定位外部依赖和模型加载调用，记录文件及行号 |
| 项目许可证识别 | 使用 ScanCode 识别根目录的 `LICENSE`、`LICENCE`、`COPYING` 等许可证文件 |
| Python 依赖冲突检查 | 查询本地 PyPI 许可证库，用 SILENCE 矩阵比较直接导入的包与项目的许可证 |
| 模型上下游追溯 | 查询 Hugging Face 模型卡，递归获取基础模型、训练数据集及许可证声明 |
| AI 许可证冲突检查 | 比较项目与模型、模型与基础模型、模型与训练数据集之间的许可证条款 |
| 人工补录 | 许可证未取得时，支持输入许可证标识或来源链接 |
| JSON 报告 | 汇总许可证、上下游关系、冲突条款和需要补充的信息，支持保存为文件 |

## 使用

运行前需要准备本地许可证数据库和 ScanCode 环境。默认数据库为 `data/bq.sqlite`。
以下命令使用项目的 Python 环境 `data/scancode/bin/python`。

扫描整个 Python 项目，检查模型上下游并保存报告。

```bash
data/scancode/bin/python -m cli /path/to/project --models -o report.json
```

遇到缺失的许可证时，允许人工补充。

```bash
data/scancode/bin/python -m cli /path/to/project --models --ask-license -o report.json
```

默认检查项目与 Python 直接依赖的许可证兼容性。

```bash
data/scancode/bin/python -m cli /path/to/project -o report.json
```

也可将单个 Python 文件作为扫描入口。

```bash
data/scancode/bin/python -m cli /path/to/project/main.py --models -o report.json
```

| 参数 | 作用 |
| --- | --- |
| `--models` | 开启 Hugging Face 模型上下游追溯和许可证比较 |
| `-o` / `--output` | 保存 JSON 报告，省略时输出到终端 |
| `--ask-license` | 缺失许可证时，读取用户输入的许可证标识或来源链接 |
| `--project-license MIT` | 手动指定项目许可证，覆盖自动识别结果 |
| `--flag-license CC-BY-NC-4.0` | 标记需要关注的模型或数据集许可证，可重复指定，需同时开启 `--models` |
| `--root` | 指定项目根目录 |
| `--db` | 指定本地许可证数据库 |

## 上下游检查

### Python 直接依赖

目录和单文件扫描都会检查源码中通过 `import`、`from ... import ...` 引用的外部包。
版本优先取项目根目录 `requirements.txt` 中的精确 `==` 声明，其次取当前环境的
已安装版本。只使用目标版本的许可证证据，不追踪传递依赖。

检查使用 [SILENCE 原始矩阵](https://github.com/osslab-pku/SILENCE/blob/main/knowledge_base/compatibility.csv)。
项目内附[矩阵副本](cli/license_rule_data/silence/compatibility.csv)和[上游许可证](cli/license_rule_data/silence/LICENSE)。
矩阵覆盖 63 种许可证，行是依赖包许可证，列是项目许可证。
按 [SILENCE 的判断逻辑](https://github.com/osslab-pku/SILENCE/blob/main/analysis.py#L39-L47)，
`0` 表示潜在冲突，`1`、`2`、`1,2` 表示兼容。方向会影响结果。
例如，MIT 项目导入 GPL-3.0-only 包会触发冲突，反向查询则兼容。

许可证标识匹配时忽略大小写和首尾空白。包名或版本有多个候选、许可证证据相互矛盾、
矩阵未收录许可证或遇到复合表达式时，工具将问题放入 `problems`，跳过该比较。
没有冲突记录时，仍需查看未完成的检查。实际义务需要结合使用和分发方式复核。

### 模型与数据集

箭头表示下游使用或依赖上游。

```text
Python 项目 → 直接加载的模型 → 基础模型
                          → 训练数据集
```

工具自动将识别出的项目许可证与直接加载的模型许可证比较，并递归检查模型卡
披露的上游关系。对每个相邻对象，逐项比较许可证的“允许、禁止、必须”态度。
上游禁止的条款要求下游也禁止，上游要求必须履行的条款要求下游也必须履行。
命中冲突时，报告记录上下游对象、条款名称和双方态度。

许可证缺失或规则库缺少对应条款时，报告记录需要补充的问题。
输入来源链接后会保留链接，许可证标识仍需确认。

## JSON 报告

| 字段 | 内容 |
| --- | --- |
| `project` | 被扫描项目的根目录 |
| `summary` | Python 文件、外部导入项、模型、数据集、冲突和问题数量 |
| `licenses` | 项目、模型、上游模型及数据集的许可证与来源 |
| `relationships` | 下游到上游的关系，直接模型调用附带源码文件和行号 |
| `conflicts` | 冲突双方、源码位置，以及 Python 包的矩阵判断或模型的冲突条款 |
| `problems` | 缺失信息、知识库缺口、无法解析的引用及扫描错误 |

`licenses` 中每项包含 `id`、`type`、`name`、`license`、`source`。
许可证未确定时 `license` 为 `null`，`source` 为文件路径、链接或 `user` 的数组。
Python 包的许可证随冲突记录输出。`summary.packages` 统计外部顶层导入名，
`summary.packages_checked` 统计其中已完成矩阵比较的导入名。

同一发行包的同一版本只计一次冲突，`locations` 汇总各处导入。下面是一个报告示例。

```json
{
  "downstream": "project",
  "upstream": "package:PyQt5",
  "version": "5.15.11",
  "method": "silence",
  "matrix_value": "0",
  "downstream_license": "MIT",
  "upstream_license": "GPL-3.0-only",
  "locations": [
    {"file": "main.py", "line": 2, "import": "PyQt5.QtWidgets"}
  ]
}
```

启用 `--models` 后，同一方向的上下游对象对只计一次冲突。
`conflicts[].locations` 列出可追溯到该冲突的各处模型加载调用，每项包含以下字段。

| 字段 | 含义 |
| --- | --- |
| `file` | 相对项目根目录的源码路径 |
| `line`、`column` | 调用起始行、列，均从 1 开始，列按 UTF-8 字节计 |
| `loader` | 解析别名后的完整加载函数名 |
| `path` | 从 `project` 经直接加载的模型到冲突上游的对象 ID 序列，最后两个 ID 对应该冲突的下游和上游 |

同一调用通过多条路径到达同一冲突时，只记录其中一条最短路径。
例如，两个文件分别加载同一模型，且该模型与其训练数据集发生冲突时，
报告会在同一条冲突的 `locations` 中列出两个文件的调用位置。

`problems` 通过 `target` 定位对象，通过 `code` 区分问题，通过 `message` 说明原因。

| 问题代码 | 含义 |
| --- | --- |
| `license_missing` | 许可证缺失或尚未确定 |
| `package_not_found` | 本地库未收录候选包 |
| `version_not_found` | 本地库未收录目标包版本 |
| `version_unknown` | 无法确定依赖的实际版本 |
| `rule_missing` | SILENCE 矩阵未收录许可证，或模型规则库没有对应条款 |
| `base_model_not_disclosed` | 模型卡未披露基础模型 |
| `datasets_not_disclosed` | 模型卡未披露训练数据集 |
| `unresolved_reference` | 模型调用、上游引用或候选依赖无法确定 |
| `traversal_limit` | 模型追溯达到深度或对象数量上限 |
| `custom_license_needs_review` | 自定义许可证需要确认具体条款 |
| `license_flagged` | 许可证命中用户指定的关注名单 |
| `scan_error` | 文件读取、解析、许可证扫描或网络查询失败 |

## 支持范围

模型调用识别支持 `transformers`、`diffusers`、`peft` 中常见模型类的
`from_pretrained()` 调用，接受字符串形式的模型 ID 和静态 `revision`。
动态模型 ID 和本地模型路径会保留为待确认的问题。

模型许可证与血缘信息来自 Hugging Face 模型卡及标签，追溯范围取决于公开披露的
元数据。模型仓库许可证原文的下载和核验待接入。
