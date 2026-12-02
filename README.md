# pairwise-prompt-template-cache

## 领域

应用开发

## 主题

提示词模板渲染与草稿绑定

## 题目描述

模板变量在渲染时按字符串替换，用户输入里含同样占位符时被二次替换；
草稿按输入自动保存，模板切换后草稿串到另一个模板；历史版本按时间
覆盖，用户想回到上一版发现已被替换；变量校验在提交时才做，缺失变量
直接发出空值；模板分享导入时按名称去重，同名模板互相覆盖。

要修的是：**渲染按一次替换；草稿按模板绑定；历史按版本追加；
校验按预检查；导入按标识区分；变量按作用域隔离。**

## 实现说明

核心模块 `ai/prompttpl.py` 用纯标准库实现了一个确定性的提示词模板
缓存（模板记录、版本链、草稿、标识索引、事件日志与重放）。六个
`ptp_*` 入口各自保留一条可复现的“缺陷路径”（旧写法）和一条真实的
“修复路径”（本模块引擎），返回的报告同时给出量化对照，由
`audit_prompttpl` / `metrics_prompttpl` 统一审计。

| 缺陷 | 入口 | 修复策略 |
| --- | --- | --- |
| 用户输入含占位符被二次替换 | `ptp_single_replace` | 一个正则对模板单次扫描，替换值原样写入、绝不重扫（`render_once`） |
| 切换模板草稿串稿 | `ptp_draft_bind` | 草稿以 `template_id` 为键绑定保存/读取，无全局草稿槽（`PromptStore.save_draft/load_draft`） |
| 历史被覆盖、旧版丢失 | `ptp_version_append` | 版本记录只追加、版本号单调递增；恢复旧版追加新版本并标记 `restored_from` |
| 缺失变量提交空值 | `ptp_precheck` | 提交/渲染前 `check_variables` 预检查，`missing`/`empty` 结构化报错并阻断 |
| 同名导入互相覆盖 | `ptp_import_identity` | 按稳定标识 `identity/uid/share_id/id` 建索引：同标识更新/幂等，同名不同标识共存 |
| 变量跨模板泄漏 | `ptp_scope_isolate` | 每次渲染从“模板声明默认作用域 + 本次请求作用域”现建解析表，渲染结束即弃 |

九个生命周期入口把修复串成完整管线：

- `load_prompttpl`：归一化规格、校验目录（非法 catalog 抛 `ValueError`）；
- `build_prompttpl`：实例化确定性 `PromptStore`（内置目录 / catalog / JSON 路径）；
- `render_prompttpl`：字典参数走真实预检查 + 单次渲染，`(1)` 返回端到端演示；
- `validate_prompttpl`：版本链哈希、标识索引、草稿绑定、占位符声明等不变量；
- `metrics_prompttpl` / `audit_prompttpl`：六项修复的量化指标与逐项审计；
- `fallback_prompttpl`：未知模板、坏导入、缺变量均结构化处理并用兜底模板安全渲染；
- `determinism_prompttpl`：整条管线跑两遍，规范哈希逐位一致；
- `replay_prompttpl`：事件流重放进全新存储，状态哈希与原存储一致。

所有 15 个入口都接受无参 / 整数种子 `1` / 字典真实参数，
`fn(1)` 均返回非 `None` 的结构化字典；演示路径不读墙钟、不用全局随机，
重复调用结果逐位一致。

## 目录

- `ai/__init__.py`
- `ai/prompttpl.py`：15 个契约入口 + 完整引擎实现
- `tests/test_prompttpl.py`：仓库自带的 15 个参数化契约用例（未修改）
- `tests/test_prompttpl_fixes.py`：追加的 47 个六项修复语义回归用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：契约测试 15 个全部通过，追加回归 47 个全部通过（合计 62 passed）。

只运行仓库自带契约测试：

```bash
python -m pytest tests/test_prompttpl.py -q
```
