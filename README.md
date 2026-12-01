# pairwise-prompt-template-cache

## 领域

应用开发

## 主题

提示词模板渲染与草稿绑定

## 说明

渲染按一次替换、草稿按模板绑定、历史按版本追加。

## 目录

- `ai/__init__.py`
- `ai/prompttpl.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_prompttpl.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
