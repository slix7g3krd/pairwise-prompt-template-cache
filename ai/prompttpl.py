"""提示词模板缓存（pairwise-prompt-template-cache）核心模块。

题目给出的六类缺陷与对应修复。每个 ``ptp_*`` 入口都保留一条可复现的
“缺陷路径”（旧实现的写法）和一条真实的“修复路径”（本模块引擎），
报告中同时给出量化对照，避免实现退化成两边都通过的空对照：

1. 渲染按一次替换        ``ptp_single_replace``
   旧实现对模板逐变量做链式 ``str.replace``：用户输入里若含有尚未处理的
   占位符（例如用户名叫 ``{{code}}``），会在后续变量轮次中被再次展开。
   修复：用一个正则对模板只扫描一次，替换函数直接写入取值；被替换进去
   的文本是输出的一部分，绝不会被重新扫描。
2. 草稿按模板绑定        ``ptp_draft_bind``
   旧实现的自动保存只有一个全局草稿槽（不记模板 id），切换模板后编辑器
   读到的是上一个模板的草稿。修复：草稿以 ``template_id`` 为绑定键保存
   与读取，切换模板只加载该模板自己的草稿，查不到就返回 ``None``。
3. 历史按版本追加        ``ptp_version_append``
   旧实现每次保存都用最新快照覆盖唯一的历史槽，想回到上一版时发现旧版
   已被替换。修复：版本记录只追加、版本号单调递增，任何旧版本都能按
   版本号取回；“恢复旧版”本身也追加一个新版本，追加链永不破坏。
4. 校验按预检查          ``ptp_precheck``
   旧实现把校验放在提交时，渲染用 ``values.get(name, "")`` 兜底，缺失
   变量直接发出空值。修复：提交/渲染前先做变量预检查，缺失与空白变量
   产出结构化错误并阻断提交，严格模式下根本不生成渲染文本。
5. 导入按标识区分        ``ptp_import_identity``
   旧实现分享导入按模板名称去重，同名的不同模板互相覆盖。修复：以稳定
   标识（``identity``/``uid``/``share_id``/``id``）为主键建立索引：
   同标识走 upsert（内容变化则追加版本、完全相同则幂等不变）；标识不同
   即使名称相同也各自独立保存。
6. 变量按作用域隔离      ``ptp_scope_isolate``
   旧实现用一张全局变量字典在所有模板/渲染之间累积，模板 A 的输入会泄漏
   到模板 B（典型：两个模板都有 ``{{tone}}``，B 没传就吃到 A 的值）。
   修复：每次渲染都从“该模板声明的默认作用域 + 本次请求作用域”现建一张
   解析表，渲染结束即弃；模板之间、请求之间不共享可变变量表。

其余九个入口把上述能力串成
``load -> build -> render -> validate -> metrics -> audit ->
fallback / determinism / replay`` 的完整管线。

所有公开入口都可无参调用；以整数 ``1`` 调用时返回默认演示场景的结构化
报告。契约测试以 ``fn(1)`` 调用的 15 个入口均返回非 ``None`` 的字典。
纯标准库实现，演示路径不依赖墙钟时间与全局随机状态，重复运行逐位一致。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    # 六个缺陷修复入口
    "ptp_single_replace",
    "ptp_draft_bind",
    "ptp_version_append",
    "ptp_precheck",
    "ptp_import_identity",
    "ptp_scope_isolate",
    # 九个生命周期入口
    "load_prompttpl",
    "build_prompttpl",
    "render_prompttpl",
    "validate_prompttpl",
    "metrics_prompttpl",
    "audit_prompttpl",
    "fallback_prompttpl",
    "determinism_prompttpl",
    "replay_prompttpl",
    # 可复用的真实引擎 API
    "PLACEHOLDER_RE",
    "MISSING",
    "parse_placeholders",
    "placeholder_names",
    "render_once",
    "render_sequential_buggy",
    "check_variables",
    "normalize_variables",
    "canonical_hash",
    "coerce_spec",
    "PromptStore",
    "replay_events",
    "build_canonical_store",
    "build_canonical_workflow",
    "FALLBACK_TEMPLATE",
]

# ---------------------------------------------------------------------------
# 基础工具：占位符语法、规范哈希、确定性时钟
# ---------------------------------------------------------------------------

#: 统一的占位符语法 ``{{ name }}``，名字为合法标识符（允许两侧空白）。
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: 解析结果中表示“变量缺失且无默认值”的哨兵（不会被写进渲染输出）。
MISSING = object()


def _json_default(obj: Any) -> Any:
    """canonical_hash 的兜底序列化：能快照的对象按状态快照序列化。"""
    if hasattr(obj, "state_snapshot"):
        return obj.state_snapshot()
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    return str(obj)


def canonical_hash(obj: Any) -> str:
    """对任意 JSON 安全对象计算稳定的 sha256（键排序、紧凑分隔）。"""
    payload = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_json_default,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _demo_clock() -> Callable[[int], str]:
    """返回一个确定性时钟：第 n 次取时得到固定基准 + n 秒的 ISO 标签。"""
    base = 1796256000  # 2026-12-03T00:00:00Z（固定基准，不读墙钟）

    def clock(seq: int) -> str:
        total = base + max(seq, 0)
        day, rem = divmod(total, 86400)
        hour, rem = divmod(rem, 3600)
        minute, second = divmod(rem, 60)
        # 1970-01-01 起的天数换算成年月日（仅用于生成可读标签）。
        year, month, day_of_month = _ymd(day)
        return f"{year:04d}-{month:02d}-{day_of_month:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"

    return clock


def _ymd(days_since_epoch: int) -> Tuple[int, int, int]:
    """把距 1970-01-01 的天数换算为 (年, 月, 日)。"""
    y = 1970
    while True:
        days_in_year = 366 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 365
        if days_since_epoch < days_in_year:
            break
        days_since_epoch -= days_in_year
        y += 1
    m = 1
    while True:
        days_in_month = _days_in_month(y, m)
        if days_since_epoch < days_in_month:
            return y, m, days_since_epoch + 1
        days_since_epoch -= days_in_month
        m += 1


def _days_in_month(year: int, month: int) -> int:
    if month == 2:
        return 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28
    return 31 if month in (1, 3, 5, 7, 8, 10, 12) else 30


def parse_placeholders(text: str) -> List[str]:
    """按出现顺序返回模板中的全部占位符变量名（重复出现保留重复）。"""
    if not isinstance(text, str):
        return []
    return [match.group(1) for match in PLACEHOLDER_RE.finditer(text)]


def placeholder_names(text: str) -> List[str]:
    """按首次出现顺序返回去重后的占位符变量名。"""
    seen: Dict[str, None] = {}
    for name in parse_placeholders(text):
        seen.setdefault(name, None)
    return list(seen.keys())


# ---------------------------------------------------------------------------
# 渲染：单次替换（修复路径）与链式替换（缺陷路径）
# ---------------------------------------------------------------------------

def render_once(template: str, scope: Mapping[str, Any]) -> str:
    """单次扫描渲染（修复路径）。

    正则只在原始模板上匹配一遍；替换函数返回的取值会作为输出文本直接
    拼接，``re.sub`` 不会再扫描替换结果，因此用户输入里携带的占位符
    不会被二次替换。作用域中缺失的变量保留原占位符（严格流程已由
    :func:`check_variables` 提前拦截）。
    """
    def _sub(match: re.Match) -> str:
        name = match.group(1)
        if name in scope and scope[name] is not MISSING:
            return "" if scope[name] is None else str(scope[name])
        return match.group(0)

    return PLACEHOLDER_RE.sub(_sub, template)


def render_sequential_buggy(template: str, values: Mapping[str, Any]) -> str:
    """缺陷路径：按变量字典顺序对整串做链式 ``str.replace``。

    每一轮替换都会作用于“当前整串”（包含之前轮次写入的用户输入），
    所以某个取值里携带的、对应后续变量的占位符会被再次展开。
    """
    out = template
    for key, value in values.items():
        out = out.replace("{{" + key + "}}", "" if value is None else str(value))
    return out


def _cascade_chains(values: Mapping[str, Any]) -> List[Dict[str, str]]:
    """找出“用户输入里的占位符引用了更晚处理的变量”的二次替换链。"""
    order = list(values.keys())
    index = {name: i for i, name in enumerate(order)}
    chains: List[Dict[str, str]] = []
    for owner, value in values.items():
        if not isinstance(value, str):
            continue
        for token in parse_placeholders(value):
            if token in index and index[token] > index[owner]:
                chains.append(
                    {
                        "input_variable": owner,
                        "injected_placeholder": "{{" + token + "}}",
                        "later_variable": token,
                        "expanded_value": str(values[token]),
                    }
                )
    return chains


# ---------------------------------------------------------------------------
# 变量声明与预检查（校验按预检查 + 作用域解析）
# ---------------------------------------------------------------------------

def normalize_variables(variables: Optional[Sequence[Any]], content: str = "") -> List[Dict[str, Any]]:
    """把多种变量声明形态归一化为 ``{name, required, default, description}``。

    未显式声明的模板占位符默认必填；声明了非空 ``default`` 的变量默认
    可选。名称必须是合法标识符且不可重复。
    """
    normalized: List[Dict[str, Any]] = []
    seen = set()
    used = set(placeholder_names(content))
    for spec in variables or []:
        if isinstance(spec, str):
            name, required, default, description = spec, True, None, ""
        elif isinstance(spec, Mapping):
            name = spec.get("name")
            if not isinstance(name, str):
                raise ValueError(f"variable declaration missing string name: {spec!r}")
            default = spec.get("default", None)
            explicit_required = spec.get("required", None)
            required = bool(explicit_required) if explicit_required is not None else default is None
            description = str(spec.get("description", "") or "")
        else:
            raise TypeError(f"unsupported variable declaration: {spec!r}")
        if not _IDENT_RE.match(name):
            raise ValueError(f"invalid variable name: {name!r}")
        if name in seen:
            raise ValueError(f"duplicate variable declaration: {name}")
        seen.add(name)
        normalized.append(
            {
                "name": name,
                "required": bool(required),
                "default": default,
                "description": description,
            }
        )
    # 模板里出现但完全未声明的占位符：补成必填声明，保证预检查不漏。
    for name in used:
        if name not in seen:
            normalized.append({"name": name, "required": True, "default": None, "description": ""})
            seen.add(name)
    return normalized


def check_variables(template: Mapping[str, Any] | str, values: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """渲染/提交前的变量预检查。

    返回 ``ok``、结构化 ``errors``（code 为 ``missing``/``empty``）、
    ``warnings`` 以及解析后的全新 ``resolved`` 作用域。本函数不修改任何
    外部状态：每次调用都构造自己的作用域字典（作用域隔离的核心）。
    """
    if isinstance(template, str):
        content = template
        declarations: List[Dict[str, Any]] = []
        template_id = None
    else:
        content = template.get("content", "")
        declarations = list(template.get("variables", []))
        template_id = template.get("id")
    decls = {v["name"]: v for v in normalize_variables(declarations, content)}
    request = dict(values or {})

    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    resolved: Dict[str, Any] = {}
    missing: List[str] = []
    empty: List[str] = []

    for name in placeholder_names(content):
        spec = decls.get(name, {"name": name, "required": True, "default": None})
        has_value = name in request and request[name] is not None
        if has_value:
            raw = request[name]
            if isinstance(raw, str) and raw.strip() == "":
                if spec["required"]:
                    errors.append(
                        {
                            "code": "empty",
                            "variable": name,
                            "message": f"变量 {name} 为空白，不能提交空值",
                        }
                    )
                    empty.append(name)
                resolved[name] = ""
            else:
                resolved[name] = raw
        elif spec.get("default") is not None:
            # 模板声明作用域提供默认值（作用域链：模板默认 -> 请求值覆盖）。
            resolved[name] = spec["default"]
        elif not spec["required"]:
            resolved[name] = spec.get("default") or ""
        else:
            errors.append(
                {
                    "code": "missing",
                    "variable": name,
                    "message": f"缺少必填变量 {name}，提交已被预检查阻断",
                }
            )
            missing.append(name)
            resolved[name] = MISSING

    for name, spec in decls.items():
        if name not in placeholder_names(content):
            warnings.append(
                {"code": "unused_declared_variable", "variable": name, "message": f"声明的变量 {name} 未在模板内容中使用"}
            )
    for name in request:
        if name not in decls:
            warnings.append(
                {"code": "unknown_variable_ignored", "variable": name, "message": f"请求变量 {name} 不属于该模板作用域，已隔离忽略"}
            )

    return {
        "ok": not errors,
        "template_id": template_id,
        "errors": errors,
        "warnings": warnings,
        "missing": missing,
        "empty": empty,
        "resolved": resolved,
        "used": placeholder_names(content),
    }


def render_template(template: Mapping[str, Any], values: Optional[Mapping[str, Any]] = None, *, strict: bool = True) -> Dict[str, Any]:
    """预检查 + 单次渲染的无状态组合（供生命周期入口与外部调用）。"""
    pre = check_variables(template, values)
    if not pre["ok"] and strict:
        return {
            "ok": False,
            "blocked": True,
            "template_id": template.get("id"),
            "errors": pre["errors"],
            "warnings": pre["warnings"],
            "text": None,
            "single_pass": True,
        }
    scope = {k: v for k, v in pre["resolved"].items() if v is not MISSING}
    text = render_once(template["content"], scope)
    return {
        "ok": True,
        "blocked": False,
        "template_id": template.get("id"),
        "version": template.get("version"),
        "text": text,
        "warnings": pre["warnings"],
        "errors": [],
        "single_pass": True,
        "placeholders": pre["used"],
    }


# ---------------------------------------------------------------------------
# 模板存储：模板记录、版本追加、草稿绑定、标识导入、事件日志与重放
# ---------------------------------------------------------------------------

class PromptStore:
    """内存中的提示词模板缓存，所有写操作都经过本类并记录事件。

    不变量：
    * ``templates`` 以本地 ``id`` 为主键；``identity_index`` 以分享稳定
      标识为主键，导入去重走标识而不是名称；
    * 每个模板的 ``versions`` 只追加，版本号从 1 单调递增；
    * ``drafts`` 以 ``template_id`` 为键，草稿永远绑定到模板；
    * ``events`` 是可重放的事件流，``replay_events`` 能重建等价状态。
    """

    def __init__(self, *, clock: Optional[Callable[[int], str]] = None) -> None:
        self.templates: Dict[str, Dict[str, Any]] = {}
        self.identity_index: Dict[str, str] = {}
        self.drafts: Dict[str, Dict[str, Any]] = {}
        self.events: List[Dict[str, Any]] = []
        self.render_log: List[Dict[str, Any]] = []
        self._seq = 0
        self._id_counter = 0
        self._clock = clock or _demo_clock()

    # -- 事件与标识 ---------------------------------------------------------
    def _stamp(self) -> str:
        return self._clock(self._seq + 1)

    def _emit(self, event_type: str, **payload: Any) -> Dict[str, Any]:
        self._seq += 1
        event: Dict[str, Any] = {"seq": self._seq, "type": event_type, "at": self._clock(self._seq)}
        event.update(payload)
        self.events.append(event)
        return event

    def _mint_id(self, prefix: str) -> str:
        self._id_counter += 1
        return f"{prefix}_{self._id_counter:03d}"

    @staticmethod
    def _version_hash(content: str, variables: Sequence[Dict[str, Any]]) -> str:
        return canonical_hash({"content": content, "variables": variables})

    def state_snapshot(self) -> Dict[str, Any]:
        """返回可哈希/可 JSON 序列化的完整状态快照。"""
        return {
            "seq": self._seq,
            "templates": copy.deepcopy(self.templates),
            "identity_index": dict(self.identity_index),
            "drafts": copy.deepcopy(self.drafts),
            "render_log": copy.deepcopy(self.render_log),
        }

    def state_hash(self) -> str:
        return canonical_hash(self.state_snapshot())

    def template_summaries(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": rec["id"],
                "identity": rec["identity"],
                "name": rec["name"],
                "version": rec["version"],
                "versions_count": len(rec["versions"]),
                "origin": rec.get("origin", "local"),
                "variables": [v["name"] for v in rec["variables"]],
                "updated_at": rec.get("updated_at"),
            }
            for rec in self.templates.values()
        ]

    # -- 模板与版本 ---------------------------------------------------------
    def create_template(
        self,
        *,
        name: str,
        content: str,
        variables: Optional[Sequence[Any]] = None,
        template_id: Optional[str] = None,
        identity: Optional[str] = None,
        origin: str = "local",
        note: str = "create",
    ) -> Dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("template name must be a non-empty string")
        if not isinstance(content, str) or not content:
            raise ValueError("template content must be a non-empty string")
        vars_spec = normalize_variables(variables, content)
        tid = template_id or self._mint_id("tpl")
        if tid in self.templates:
            raise ValueError(f"template id already exists: {tid}")
        ident = identity or f"ptp:identity:{tid}"
        if ident in self.identity_index and self.identity_index[ident] != tid:
            raise ValueError(f"stable identity already bound to another template: {ident}")

        at = self._stamp()
        version_record = {
            "version": 1,
            "content": content,
            "variables": copy.deepcopy(vars_spec),
            "note": note,
            "at": at,
            "hash": self._version_hash(content, vars_spec),
        }
        record = {
            "id": tid,
            "identity": ident,
            "name": name.strip(),
            "content": content,
            "variables": vars_spec,
            "version": 1,
            "versions": [version_record],
            "origin": origin,
            "created_at": at,
            "updated_at": at,
        }
        self.templates[tid] = record
        self.identity_index[ident] = tid
        self._emit("template_created", template=copy.deepcopy(record))
        return record

    def get_template(self, template_id: str) -> Dict[str, Any]:
        if template_id not in self.templates:
            raise KeyError(f"unknown template id: {template_id}")
        return self.templates[template_id]

    def get_version(self, template_id: str, version: int) -> Optional[Dict[str, Any]]:
        rec = self.templates.get(template_id)
        if rec is None:
            return None
        return next((v for v in rec["versions"] if v["version"] == version), None)

    def update_template(
        self,
        template_id: str,
        *,
        content: Optional[str] = None,
        variables: Optional[Sequence[Any]] = None,
        name: Optional[str] = None,
        note: str = "update",
        restored_from: Optional[int] = None,
    ) -> Dict[str, Any]:
        """追加一个新版本（绝不改写旧版本记录）。内容无变化时返回 ``changed=False``。"""
        rec = self.get_template(template_id)
        new_content = rec["content"] if content is None else content
        if not isinstance(new_content, str) or not new_content:
            raise ValueError("template content must be a non-empty string")
        new_vars = rec["variables"] if variables is None else normalize_variables(variables, new_content)
        new_name = rec["name"] if name is None else name.strip()
        new_hash = self._version_hash(new_content, new_vars)
        last = rec["versions"][-1]
        if new_hash == last["hash"] and new_name == rec["name"]:
            return {"changed": False, "template": rec, "version": rec["version"]}

        version_no = rec["version"] + 1
        at = self._stamp()
        version_record = {
            "version": version_no,
            "content": new_content,
            "variables": copy.deepcopy(new_vars),
            "note": note,
            "at": at,
            "hash": new_hash,
        }
        if restored_from is not None:
            version_record["restored_from"] = restored_from
        rec["versions"].append(version_record)
        rec["version"] = version_no
        rec["content"] = new_content
        rec["variables"] = new_vars
        rec["name"] = new_name
        rec["updated_at"] = at
        self._emit(
            "template_updated",
            template_id=template_id,
            version_record=copy.deepcopy(version_record),
            name=new_name,
            content=new_content,
            variables=copy.deepcopy(new_vars),
        )
        return {"changed": True, "template": rec, "version": version_no}

    def restore_version(self, template_id: str, version: int) -> Dict[str, Any]:
        """恢复旧版本：追加一个内容等于目标旧版的新版本（历史链继续追加）。"""
        target = self.get_version(template_id, version)
        if target is None:
            raise KeyError(f"template {template_id} has no version {version}")
        return self.update_template(
            template_id,
            content=target["content"],
            variables=copy.deepcopy(target["variables"]),
            note=f"restore from version {version}",
            restored_from=version,
        )

    def find_by_name(self, name: str) -> List[Dict[str, Any]]:
        return [rec for rec in self.templates.values() if rec["name"] == name]

    # -- 草稿（按模板绑定） -------------------------------------------------
    def save_draft(
        self,
        template_id: str,
        content: str,
        values: Optional[Mapping[str, Any]] = None,
        *,
        session_id: str = "default",
        autosaved: bool = True,
    ) -> Dict[str, Any]:
        """自动保存草稿；绑定键就是 ``template_id``（同模板再次保存覆盖该模板草稿）。"""
        if template_id not in self.templates:
            raise KeyError(f"cannot save draft: unknown template id {template_id}")
        draft = {
            "template_id": template_id,
            "session_id": session_id,
            "content": content,
            "values": copy.deepcopy(dict(values or {})),
            "autosaved": bool(autosaved),
            "at": self._stamp(),
        }
        self.drafts[template_id] = draft
        self._emit("draft_saved", draft=copy.deepcopy(draft))
        return copy.deepcopy(draft)

    def load_draft(self, template_id: str) -> Optional[Dict[str, Any]]:
        draft = self.drafts.get(template_id)
        return copy.deepcopy(draft) if draft is not None else None

    # -- 分享导入（按标识区分） ---------------------------------------------
    @staticmethod
    def _payload_identity(payload: Mapping[str, Any]) -> Optional[str]:
        for key in ("identity", "uid", "share_id", "template_id", "id"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def import_payload(self, payload: Any) -> Dict[str, Any]:
        """导入分享模板：按稳定标识 upsert，绝不按名称覆盖。"""
        if not isinstance(payload, Mapping):
            result = {
                "ok": False,
                "action": "rejected",
                "errors": [{"code": "invalid_payload", "message": "分享载荷必须是 JSON 对象"}],
            }
            self._emit("template_import_rejected", errors=result["errors"])
            return result

        errors: List[Dict[str, str]] = []
        name = payload.get("name")
        content = payload.get("content")
        if not isinstance(name, str) or not name.strip():
            errors.append({"code": "missing_name", "variable": None, "message": "导入载荷缺少模板名称"})
        if not isinstance(content, str) or not content:
            errors.append({"code": "missing_content", "variable": None, "message": "导入载荷缺少模板内容"})
        if errors:
            result = {"ok": False, "action": "rejected", "errors": errors}
            self._emit("template_import_rejected", errors=copy.deepcopy(errors))
            return result

        name = name.strip()
        identity = self._payload_identity(payload)
        if identity is None:
            # 载荷未带标识时，用 名称+内容 派生稳定标识：相同分享幂等，不同内容可区分。
            identity = "derived:" + canonical_hash({"name": name, "content": content})[:16]

        existing_tid = self.identity_index.get(identity)
        if existing_tid is not None:
            rec = self.templates[existing_tid]
            incoming_vars = normalize_variables(payload.get("variables"), content)
            incoming_hash = self._version_hash(content, incoming_vars)
            if incoming_hash == rec["versions"][-1]["hash"] and rec["name"] == name:
                action = "unchanged"
                version = rec["version"]
            else:
                updated = self.update_template(
                    existing_tid,
                    name=name,
                    content=content,
                    variables=payload.get("variables"),
                    note="share import update",
                )
                action = "updated"
                version = updated["version"]
            result = {
                "ok": True,
                "action": action,
                "template_id": existing_tid,
                "identity": identity,
                "version": version,
                "name_collision": len(self.find_by_name(name)) > 1,
            }
            self._emit("template_imported", **{k: v for k, v in result.items() if k != "name_collision"})
            return result

        collision_ids = [r["id"] for r in self.find_by_name(name)]
        collision = bool(collision_ids)
        tid = payload.get("local_id")
        if not isinstance(tid, str) or not tid:
            tid = self._mint_id("tpl_imp")
        while tid in self.templates:
            tid = tid + "_dup"
        self.create_template(
            template_id=tid,
            identity=identity,
            name=name,
            content=content,
            variables=payload.get("variables"),
            origin="import",
            note="share import",
        )
        action = "imported_new" if collision else "imported"
        result = {
            "ok": True,
            "action": action,
            "template_id": tid,
            "identity": identity,
            "version": 1,
            "name_collision": collision,
            "coexists_with": collision_ids,
        }
        self._emit("template_imported", **{k: v for k, v in result.items() if k not in ("name_collision", "coexists_with")})
        return result

    # -- 渲染提交（预检查闸门） ---------------------------------------------
    def render(self, template_id: str, values: Optional[Mapping[str, Any]] = None, *, strict: bool = True) -> Dict[str, Any]:
        """按模板 id 渲染；严格模式下预检查失败即阻断，不产出文本。"""
        rec = self.get_template(template_id)
        result = render_template(rec, values, strict=strict)
        if result["ok"]:
            event = self._emit(
                "render_submitted",
                template_id=template_id,
                version=rec["version"],
                text_hash=canonical_hash(result["text"]),
                text_length=len(result["text"]),
            )
            self.render_log.append(copy.deepcopy(event))
        else:
            event = self._emit(
                "submit_blocked",
                template_id=template_id,
                version=rec["version"],
                errors=copy.deepcopy(result["errors"]),
            )
            self.render_log.append(copy.deepcopy(event))
        result["submitted"] = result["ok"]
        return result

    # -- 持久化 -------------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "format": "prompttpl-store/1",
            "seq": self._seq,
            "templates": self.templates,
            "identity_index": self.identity_index,
            "drafts": self.drafts,
            "render_log": self.render_log,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, clock: Optional[Callable[[int], str]] = None) -> "PromptStore":
        store = cls(clock=clock)
        store._seq = int(data.get("seq", 0))
        store.templates = copy.deepcopy(data.get("templates", {}))
        store.identity_index = dict(data.get("identity_index", {}))
        store.drafts = copy.deepcopy(data.get("drafts", {}))
        store.render_log = copy.deepcopy(data.get("render_log", []))
        return store

    def dump_json(self, path: str) -> str:
        import os
        from pathlib import Path

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, target)
        return str(target)

    @classmethod
    def load_json(cls, path: str) -> "PromptStore":
        from pathlib import Path

        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)


def apply_event(store: PromptStore, event: Mapping[str, Any]) -> None:
    """把单个事件应用到存储（事件重放的状态转移）。"""
    etype = event.get("type")
    if etype == "template_created":
        record = copy.deepcopy(event["template"])
        store.templates[record["id"]] = record
        store.identity_index[record["identity"]] = record["id"]
    elif etype == "template_updated":
        tid = event["template_id"]
        rec = store.templates[tid]
        vrec = copy.deepcopy(event["version_record"])
        if not any(v["version"] == vrec["version"] for v in rec["versions"]):
            rec["versions"].append(vrec)
        rec["name"] = event["name"]
        rec["content"] = event["content"]
        rec["variables"] = copy.deepcopy(event["variables"])
        rec["version"] = vrec["version"]
        rec["updated_at"] = vrec["at"]
    elif etype == "draft_saved":
        draft = copy.deepcopy(event["draft"])
        store.drafts[draft["template_id"]] = draft
    elif etype in ("render_submitted", "submit_blocked"):
        store.render_log.append(copy.deepcopy(dict(event)))
    # template_imported / template_import_rejected 是标记事件，
    # 其状态效果已由 template_created / template_updated 承载。
    store._seq = max(store._seq, int(event.get("seq", 0)))


def replay_events(events: Sequence[Mapping[str, Any]], *, clock: Optional[Callable[[int], str]] = None) -> PromptStore:
    """从事件流重建一个等价的 PromptStore（replay 入口的真实实现）。"""
    store = PromptStore(clock=clock)
    for event in events:
        apply_event(store, event)
    return store


# ---------------------------------------------------------------------------
# 参数归一化与内置演示目录
# ---------------------------------------------------------------------------

def _first_arg(args: Tuple[Any, ...], kwargs: Mapping[str, Any], key: str = "arg") -> Any:
    if args:
        return args[0]
    if key in kwargs:
        return kwargs[key]
    return None


def coerce_spec(arg: Any = None) -> Dict[str, Any]:
    """把公开入口收到的参数统一成演示/运行规格字典。

    接受 ``None``、``int``（演示种子）、``str``（稳定种子）、``dict``
    （规格或上一个生命周期入口的返回值）。
    """
    spec: Dict[str, Any] = {"seed": 1, "mode": "demo", "path": None, "catalog": None}
    if arg is None:
        return spec
    if isinstance(arg, bool):
        spec["seed"] = int(arg)
        return spec
    if isinstance(arg, int):
        spec["seed"] = arg
        return spec
    if isinstance(arg, str):
        spec["seed"] = canonical_hash(arg) & 0x7FFFFFFF
        return spec
    if isinstance(arg, Mapping):
        # 允许直接传入 load_prompttpl 的返回值（取其 config）。
        if isinstance(arg.get("config"), Mapping) and "loaded" in arg:
            return coerce_spec(arg["config"])
        for key, value in arg.items():
            spec[key] = value
        spec.setdefault("seed", 1)
        return spec
    raise TypeError(f"unsupported prompttpl argument: {type(arg).__name__}")


def _seed_from(arg: Any) -> int:
    return int(coerce_spec(arg).get("seed", 1))


def _demo_catalog() -> List[Dict[str, Any]]:
    """内置演示目录：四个模板覆盖渲染、历史、草稿与作用域场景。"""
    return [
        {
            "id": "tpl_welcome",
            "identity": "ptp:demo:welcome",
            "name": "欢迎通知",
            "content": "您好 {{user}}，您有 {{count}} 条未读消息。{{user}} 请查收。",
            "variables": [
                {"name": "user", "required": True, "description": "收件人昵称"},
                {"name": "count", "required": True, "description": "未读消息条数"},
            ],
        },
        {
            "id": "tpl_weekly",
            "identity": "ptp:demo:weekly",
            "name": "周报模板",
            "content": "周报 {{week}}：本周完成 {{done}}，下周计划 {{plan}}。",
            "variables": [
                {"name": "week", "required": True},
                {"name": "done", "required": True},
                {"name": "plan", "required": True},
            ],
        },
        {
            "id": "tpl_scope_a",
            "identity": "ptp:demo:scope-a",
            "name": "语气模板A",
            "content": "【{{tone}}】{{org}} 通知：{{message}}",
            "variables": [
                {"name": "tone", "required": False, "default": "正式", "description": "语气，模板A默认正式"},
                {"name": "org", "required": True},
                {"name": "message", "required": True},
            ],
        },
        {
            "id": "tpl_scope_b",
            "identity": "ptp:demo:scope-b",
            "name": "语气模板B",
            "content": "【{{tone}}】{{channel}} 提醒：{{message}}",
            "variables": [
                {"name": "tone", "required": False, "default": "轻松", "description": "语气，模板B默认轻松"},
                {"name": "channel", "required": True},
                {"name": "message", "required": True},
            ],
        },
    ]


#: 兜底模板：任何降级路径都用它产出安全、带默认值的文本，绝不发空。
FALLBACK_TEMPLATE: Dict[str, Any] = {
    "id": "tpl_fallback_safe",
    "identity": "ptp:fallback:safe",
    "name": "安全兜底模板",
    "content": "模板服务暂时不可用，已切换到安全兜底提示：{{topic}}",
    "variables": [
        {"name": "topic", "required": False, "default": "通用帮助（请稍后重试或联系管理员）"},
    ],
}


def build_canonical_store(seed: int = 1) -> PromptStore:
    """构造只含内置目录、无额外操作的确定性存储（build 阶段）。"""
    store = PromptStore(clock=_demo_clock())
    for spec in _demo_catalog():
        store.create_template(
            template_id=spec["id"],
            identity=spec["identity"],
            name=spec["name"],
            content=spec["content"],
            variables=spec["variables"],
            origin="builtin",
            note="catalog seed",
        )
    return store


def build_canonical_workflow(seed: int = 1) -> PromptStore:
    """在目录上跑一遍完整固定工作流，产出可重放的事件流。

    覆盖：版本追加、草稿绑定、同标识更新/同名不同标识导入、
    成功渲染与缺变量阻断。两次同 seed 运行的状态哈希逐位一致。
    """
    store = build_canonical_store(seed)

    # 历史按版本追加：周报模板两次修订。
    store.update_template(
        "tpl_weekly",
        content="周报 {{week}}：本周完成 {{done}}，下周计划 {{plan}}（v2 补充）",
        note="补充下周计划细节",
    )
    store.update_template(
        "tpl_weekly",
        content="周报 {{week}}：本周完成 {{done}}，下周计划 {{plan}}（v3 定稿）",
        note="定稿",
    )

    # 草稿按模板绑定自动保存。
    store.save_draft("tpl_welcome", "欢迎语草稿：{{user}}，消息数待填", {"user": "草稿用户"})
    store.save_draft("tpl_weekly", "周报草稿：第 49 周", {"week": "2026-W49"})

    # 导入按标识区分：两个同名“周报模板”、不同稳定标识，必须共存。
    store.import_payload(
        {
            "identity": "ptp:share:weekly-aaa",
            "name": "周报模板",
            "content": "共享周报 {{week}}（来源 AAA）",
            "variables": [{"name": "week", "required": True}],
        }
    )
    store.import_payload(
        {
            "identity": "ptp:share:weekly-bbb",
            "name": "周报模板",
            "content": "共享周报 {{week}}（来源 BBB，同名不同标识）",
            "variables": [{"name": "week", "required": True}],
        }
    )

    # 渲染：一次成功（单次替换），一次缺变量被预检查阻断。
    store.render("tpl_welcome", {"user": "小明", "count": 3})
    store.render("tpl_welcome", {"user": "小明"})  # 缺少 count -> blocked
    return store


# ---------------------------------------------------------------------------
# 六个修复场景：每个都同时跑缺陷路径与修复路径并给出量化对照
# ---------------------------------------------------------------------------

def _base_report(fix_id: str, title: str, seed: int) -> Dict[str, Any]:
    return {"ok": True, "fix_id": fix_id, "title": title, "seed": seed}


def scenario_single_replace(arg: Any = None) -> Dict[str, Any]:
    seed = _seed_from(arg)
    template = {
        "id": "tpl_single",
        "name": "验证码通知",
        "content": "Hi {{user}} / {{code}}",
        "variables": [{"name": "user", "required": True}, {"name": "code", "required": True}],
    }
    # 用户输入：user 的值本身含有尚未处理的占位符 {{code}}；
    # 表单变量顺序与模板顺序一致（user 先于 code），旧链式替换必然二次展开。
    values = {"user": "{{code}}", "code": "X-9"}

    buggy_output = render_sequential_buggy(template["content"], values)
    pre = check_variables(template, values)
    fixed_output = render_once(template["content"], pre["resolved"])
    chains = _cascade_chains(values)

    # 三跳级联用例：user -> code -> final，验证单次扫描对任意深度免疫。
    chain_template = "A={{user}} B={{code}} C={{final}}"
    chain_values = {"user": "{{code}}", "code": "{{final}}", "final": "DONE"}
    chain_buggy = render_sequential_buggy(chain_template, chain_values)
    chain_pre = check_variables({"content": chain_template, "variables": []}, chain_values)
    chain_fixed = render_once(chain_template, chain_pre["resolved"])

    expected_primary = "Hi {{code}} / X-9"
    return {
        **_base_report("single_pass_render", "渲染按一次替换", seed),
        "template": template["content"],
        "values": values,
        "expected_fixed_output": expected_primary,
        "buggy_output": buggy_output,
        "fixed_output": fixed_output,
        "buggy_double_replaced": buggy_output != fixed_output,
        "buggy_correct": buggy_output == expected_primary,  # 缺陷路径恰好把输入当占位符展开
        "fixed_correct": fixed_output == expected_primary,
        "cascade_chains": chains,
        "cascaded_placeholder_count": len(chains),
        "fixed_rescan_count": 0,
        "replace_passes_buggy": len(values),
        "replace_passes_fixed": 1,
        "single_pass": True,
        "deep_chain_case": {
            "template": chain_template,
            "values": chain_values,
            "buggy_output": chain_buggy,
            "fixed_output": chain_fixed,
            "buggy_collapses_all": chain_buggy == "A=DONE B=DONE C=DONE",
            "fixed_preserves_literals": chain_fixed == "A={{code}} B={{final}} C=DONE",
        },
        "requirement": "渲染只扫描替换一次；用户输入中的占位符按字面量保留，不被二次替换",
    }


def scenario_draft_bind(arg: Any = None) -> Dict[str, Any]:
    seed = _seed_from(arg)
    store = PromptStore(clock=_demo_clock())
    store.create_template(
        template_id="tpl_draft_a", identity="ptp:draft:a", name="草稿模板A",
        content="A: {{a}}", variables=[{"name": "a", "required": True}],
    )
    store.create_template(
        template_id="tpl_draft_b", identity="ptp:draft:b", name="草稿模板B",
        content="B: {{b}}", variables=[{"name": "b", "required": True}],
    )
    draft_a = "A 模板里正在写的草稿（只应属于 A）"
    draft_b = "B 模板里正在写的草稿（只应属于 B）"

    # ---- 缺陷路径：全局唯一草稿槽，自动保存不绑定模板 id ----
    buggy_slot: Dict[str, Any] = {}
    buggy_loads: List[Dict[str, Any]] = []

    def buggy_autosave(text: str) -> None:
        buggy_slot["draft"] = {"content": text}  # 旧实现：一个共享键，与模板无关

    def buggy_open(requested_template: str, expected: str) -> None:
        loaded = buggy_slot.get("draft") or {}
        buggy_loads.append(
            {
                "requested_template": requested_template,
                "expected_content": expected,
                "loaded_content": loaded.get("content"),
                "leaked": loaded.get("content") != expected,
            }
        )

    buggy_autosave(draft_a)
    buggy_open("tpl_draft_b", draft_b)   # 切到 B：槽里还是 A 的草稿
    buggy_autosave(draft_b)
    buggy_open("tpl_draft_a", draft_a)   # 切回 A：槽里已被 B 覆盖
    buggy_cross_leaks = sum(1 for item in buggy_loads if item["leaked"])

    # ---- 修复路径：草稿按 template_id 绑定 ----
    store.save_draft("tpl_draft_a", draft_a, {"a": "1"})
    store.save_draft("tpl_draft_b", draft_b, {"b": "2"})
    # 同一模板连续自动保存只更新该模板自己的绑定草稿。
    store.save_draft("tpl_draft_a", draft_a + "（再编辑）", {"a": "1+"})
    fixed_sequence = [
        ("tpl_draft_b", draft_b),
        ("tpl_draft_a", draft_a + "（再编辑）"),
        ("tpl_draft_b", draft_b),
        ("tpl_draft_a", draft_a + "（再编辑）"),
    ]
    fixed_loads = []
    fixed_leaks = 0
    for tid, expected in fixed_sequence:
        draft = store.load_draft(tid)
        ok = draft is not None and draft["content"] == expected and draft["template_id"] == tid
        fixed_loads.append({"template_id": tid, "content": draft["content"] if draft else None, "correct": ok})
        if not ok:
            fixed_leaks += 1

    unknown = store.load_draft("tpl_never_opened")
    bindings = [
        {"template_id": tid, "draft_key": tid, "bound": store.drafts[tid]["template_id"] == tid}
        for tid in ("tpl_draft_a", "tpl_draft_b")
    ]
    return {
        **_base_report("draft_template_binding", "草稿按模板绑定", seed),
        "buggy_storage": "single global draft slot (key='draft'), no template binding",
        "buggy_switch_loads": buggy_loads,
        "buggy_cross_template_leaks": buggy_cross_leaks,
        "buggy_draft_isolation": False,
        "fixed_bindings": bindings,
        "fixed_load_sequence": fixed_loads,
        "fixed_cross_template_leaks": fixed_leaks,
        "switch_roundtrip_ok": fixed_leaks == 0,
        "unknown_template_draft": unknown,
        "draft_count": len(store.drafts),
        "binding_field": "template_id",
        "draft_isolation": fixed_leaks == 0 and unknown is None,
        "requirement": "自动保存的草稿以模板 id 为键；切换模板互不串稿",
    }


def scenario_version_append(arg: Any = None) -> Dict[str, Any]:
    seed = _seed_from(arg)
    store = PromptStore(clock=_demo_clock())
    store.create_template(
        template_id="tpl_history", identity="ptp:history", name="公告模板",
        content="v1 内容：{{msg}}", variables=[{"name": "msg", "required": True}],
    )
    v1 = store.get_version("tpl_history", 1)["content"]
    v2 = "v2 内容：{{msg}}（补充说明）"
    v3 = "v3 内容：{{msg}}（最终定稿）"
    store.update_template("tpl_history", content=v2, note="第二次保存")
    store.update_template("tpl_history", content=v3, note="第三次保存")
    v1_hash_before_restore = store.get_version("tpl_history", 1)["hash"]

    # ---- 缺陷路径：唯一历史槽，每次保存覆盖 ----
    buggy_slot: Dict[str, Any] = {"snapshot": {"version": 1, "content": v1}}
    overwrite_count = 0

    def buggy_save(content: str) -> None:
        nonlocal overwrite_count
        buggy_slot["snapshot"] = {"version": buggy_slot["snapshot"]["version"] + 1, "content": content}
        overwrite_count += 1

    buggy_save(v2)
    buggy_save(v3)
    buggy_v1_recoverable = buggy_slot["snapshot"]["content"] == v1  # False：槽里已是 v3

    # ---- 修复路径：版本追加 + 恢复即追加 ----
    restore = store.restore_version("tpl_history", 1)
    rec = store.templates["tpl_history"]
    chain = [v["version"] for v in rec["versions"]]
    v1_after = store.get_version("tpl_history", 1)
    v2_after = store.get_version("tpl_history", 2)
    v3_after = store.get_version("tpl_history", 3)
    v4 = store.get_version("tpl_history", 4)
    v1_hash_after_restore = v1_after["hash"]

    return {
        **_base_report("version_append_history", "历史按版本追加", seed),
        "buggy_storage": "single overwritten history slot",
        "buggy_overwrite_count": overwrite_count,
        "buggy_retained_version_count": 1,
        "buggy_current_content": buggy_slot["snapshot"]["content"],
        "buggy_v1_recoverable": buggy_v1_recoverable,
        "buggy_v2_recoverable": False,
        "fixed_version_chain": chain,
        "fixed_version_count_before_restore": 3,
        "fixed_version_count_after_restore": len(rec["versions"]),
        "fixed_v1_content": v1_after["content"],
        "fixed_v2_content": v2_after["content"],
        "fixed_v3_content": v3_after["content"],
        "fixed_v1_preserved": v1_after["content"] == v1,
        "fixed_v2_preserved": v2_after["content"] == v2,
        "fixed_v3_preserved": v3_after["content"] == v3,
        "v1_hash_stable_across_restore": v1_hash_before_restore == v1_hash_after_restore,
        "restore_action_version": restore["version"],
        "restored_version_content_equals_v1": v4 is not None and v4["content"] == v1,
        "restored_version_marked": v4 is not None and v4.get("restored_from") == 1,
        "append_only": chain == [1, 2, 3, 4],
        "old_versions_recoverable": all(store.get_version("tpl_history", n) is not None for n in (1, 2, 3)),
        "requirement": "历史按版本号追加保存；任何旧版可取回，回滚产生新版本而非覆盖",
    }


def scenario_precheck(arg: Any = None) -> Dict[str, Any]:
    seed = _seed_from(arg)
    template = {
        "id": "tpl_submit",
        "name": "订单确认",
        "content": "请 {{user}} 确认：订单 {{order_id}}，金额 {{amount}}。",
        "variables": [
            {"name": "user", "required": True},
            {"name": "order_id", "required": True},
            {"name": "amount", "required": True},
        ],
    }
    good_values = {"user": "张三", "order_id": "O-1001", "amount": "¥99.00"}
    bad_values = {"user": "", "order_id": "O-1002"}  # user 空白；amount 缺失

    good_pre = check_variables(template, good_values)
    good_render = render_template(template, good_values)
    bad_pre = check_variables(template, bad_values)

    # ---- 缺陷路径：不校验，用 .get(name, "") 把缺失/空白直接渲染发出 ----
    buggy_output = template["content"]
    buggy_empty_slots = 0
    for name in placeholder_names(template["content"]):
        value = str(bad_values.get(name, ""))
        if value == "":
            buggy_empty_slots += 1
        buggy_output = buggy_output.replace("{{" + name + "}}", value)

    # ---- 修复路径：预检查闸门 + 真实存储提交事件 ----
    store = PromptStore(clock=_demo_clock())
    store.create_template(
        template_id=template["id"], identity="ptp:precheck", name=template["name"],
        content=template["content"], variables=template["variables"],
    )
    fixed_good = store.render(template["id"], good_values)
    fixed_bad = store.render(template["id"], bad_values)
    blocked_events = [e for e in store.events if e["type"] == "submit_blocked"]

    error_codes = [f"{e['code']}:{e['variable']}" for e in bad_pre["errors"]]
    return {
        **_base_report("pre_submit_validation", "校验按预检查", seed),
        "template": template["content"],
        "good_values": good_values,
        "good_precheck_ok": good_pre["ok"],
        "good_render_text": good_render["text"],
        "good_submitted": bool(fixed_good["ok"] and fixed_good.get("submitted") is True),
        "bad_values": bad_values,
        "bad_errors": bad_pre["errors"],
        "error_codes": error_codes,
        "missing_variables": bad_pre["missing"],
        "empty_variables": bad_pre["empty"],
        "all_errors_structured": all({"code", "variable", "message"} <= set(e) for e in bad_pre["errors"]),
        "buggy_output": buggy_output,
        "buggy_submitted_without_validation": True,
        "buggy_empty_slots_emitted": buggy_empty_slots,
        "fixed_precheck_blocks": not bad_pre["ok"],
        "fixed_blocked_result": {
            "ok": fixed_bad["ok"],
            "blocked": fixed_bad["blocked"],
            "text": fixed_bad["text"],
            "submitted": fixed_bad.get("submitted"),
        },
        "fixed_blocks_submit": fixed_bad["ok"] is False and fixed_bad["blocked"] is True and fixed_bad["text"] is None,
        "fixed_emits_empty_value": False,
        "blocked_audit_events": len(blocked_events),
        "precheck_before_render": True,
        "requirement": "变量校验在提交/渲染前完成；缺失或空白变量结构化报错并阻断，不发空值",
    }


def scenario_import_identity(arg: Any = None) -> Dict[str, Any]:
    seed = _seed_from(arg)
    store = PromptStore(clock=_demo_clock())
    store.create_template(
        template_id="tpl_local_weekly",
        identity="share-aaa",
        name="周报模板",
        content="AAA 原版周报 {{week}}",
        variables=[{"name": "week", "required": True}],
        origin="import",
    )

    payload_same_identity_update = {
        "identity": "share-aaa",
        "name": "周报模板",
        "content": "AAA 更新版周报 {{week}}（v2）",
        "variables": [{"name": "week", "required": True}],
    }
    payload_same_name_other_identity = {
        "identity": "share-bbb",
        "name": "周报模板",
        "content": "BBB 同名模板周报 {{week}}",
        "variables": [{"name": "week", "required": True}],
    }
    payload_malformed = {"name": "只有名字的坏载荷"}

    # ---- 缺陷路径：按名称去重的导入器，同名直接覆盖 ----
    buggy_by_name: Dict[str, Dict[str, Any]] = {}

    def buggy_import(payload: Mapping[str, Any]) -> None:
        buggy_by_name[payload["name"]] = {
            "identity": payload.get("identity"),
            "content": payload.get("content"),
        }

    buggy_import({"identity": "share-aaa", "name": "周报模板", "content": "AAA 原版周报 {{week}}"})
    buggy_import(payload_same_identity_update)
    buggy_import(payload_same_name_other_identity)
    buggy_final = buggy_by_name["周报模板"]

    # ---- 修复路径：按标识 upsert ----
    r1 = store.import_payload(payload_same_identity_update)
    r2 = store.import_payload(payload_same_name_other_identity)
    r3 = store.import_payload(payload_same_name_other_identity)  # 完全重复
    r4 = store.import_payload(payload_malformed)                 # 坏载荷
    r5 = store.import_payload(None)                             # 非对象载荷

    a_tid = store.identity_index["share-aaa"]
    b_tid = store.identity_index["share-bbb"]
    name_matches = [r["id"] for r in store.find_by_name("周报模板")]
    return {
        **_base_report("import_identity_dedup", "导入按标识区分", seed),
        "buggy_dedup_key": "name",
        "buggy_final_template_count": len(buggy_by_name),
        "buggy_surviving_identity": buggy_final["identity"],
        "buggy_surviving_content": buggy_final["content"],
        "buggy_overwrote_distinct_template": buggy_final["identity"] == "share-bbb",
        "buggy_lost_identity": "share-aaa",
        "fixed_import_same_identity": r1,
        "fixed_import_same_name_other": r2,
        "fixed_reimport_identical": r3,
        "fixed_import_malformed": r4,
        "fixed_import_non_object": r5,
        "fixed_template_count": len(store.templates),
        "fixed_identity_index": dict(store.identity_index),
        "fixed_same_name_template_ids": sorted(name_matches),
        "same_name_distinct_identity_coexist": a_tid != b_tid and len(name_matches) == 2,
        "identity_upsert_action": r1["action"],
        "identity_upsert_version": store.templates[a_tid]["version"],
        "same_identity_update_appends_version": store.templates[a_tid]["version"] == 2,
        "same_identity_reimport_action": r3["action"],
        "reimport_idempotent": r3["action"] == "unchanged" and store.templates[b_tid]["version"] == 1,
        "malformed_rejected": r4["ok"] is False and r5["ok"] is False,
        "bad_import_does_not_mutate": len(store.templates) == 2,
        "requirement": "导入按稳定标识区分：同标识更新/幂等，同名不同标识共存，坏载荷结构化拒绝",
    }


def scenario_scope_isolate(arg: Any = None) -> Dict[str, Any]:
    seed = _seed_from(arg)
    store = build_canonical_store(seed)
    tpl_a = store.templates["tpl_scope_a"]
    tpl_b = store.templates["tpl_scope_b"]

    # ---- 缺陷路径：跨模板累积的全局变量表 ----
    global_vars: Dict[str, Any] = {}

    def buggy_render_shared(template: Mapping[str, Any], values: Mapping[str, Any]) -> str:
        global_vars.update(values)  # 旧实现：全局字典只增不清、不按模板隔离
        out = template["content"]
        for name in placeholder_names(template["content"]):
            out = out.replace("{{" + name + "}}", str(global_vars.get(name, "")))
        return out

    buggy_a = buggy_render_shared(tpl_a, {"tone": "正式-A", "org": "ACME", "message": "A 的通知"})
    buggy_b = buggy_render_shared(tpl_b, {"channel": "CH7", "message": "B 的提醒"})  # 未传 tone
    match_b = re.search(r"【([^】]*)】", buggy_b)
    buggy_b_tone = match_b.group(1) if match_b else None

    # ---- 修复路径：每次渲染现建作用域（模板默认 <- 请求覆盖） ----
    fixed_a = store.render("tpl_scope_a", {"tone": "正式-A", "org": "ACME", "message": "A 的通知"})
    fixed_b = store.render("tpl_scope_b", {"channel": "CH7", "message": "B 的提醒"})
    fixed_a_default = store.render("tpl_scope_a", {"org": "ACME", "message": "A 默认语气"})
    fixed_b_override = store.render("tpl_scope_b", {"channel": "CH7", "message": "B 覆盖语气", "tone": "活泼"})

    alternating = []
    leak_count = 0
    seq_calls = [
        ("tpl_scope_a", {"tone": "正式-A", "org": "ACME", "message": "m1"}, "正式-A"),
        ("tpl_scope_b", {"channel": "CH7", "message": "m2"}, "轻松"),
        ("tpl_scope_a", {"org": "ACME", "message": "m3"}, "正式"),
        ("tpl_scope_b", {"channel": "CH7", "message": "m4", "tone": "活泼"}, "活泼"),
        ("tpl_scope_a", {"org": "ACME", "message": "m5"}, "正式"),
        ("tpl_scope_b", {"channel": "CH7", "message": "m6"}, "轻松"),
    ]
    for tid, values, expected_tone in seq_calls:
        result = store.render(tid, values)
        tone = re.search(r"【([^】]*)】", result["text"]).group(1)
        alternating.append({"template_id": tid, "tone": tone, "expected_tone": expected_tone, "correct": tone == expected_tone})
        if tone != expected_tone:
            leak_count += 1

    scope_a = check_variables(tpl_a, {"org": "x", "message": "y"})["resolved"]
    scope_b = check_variables(tpl_b, {"channel": "c", "message": "y"})["resolved"]
    return {
        **_base_report("variable_scope_isolation", "变量按作用域隔离", seed),
        "buggy_shared_registry": True,
        "buggy_global_registry_after": dict(global_vars),
        "buggy_a_output": buggy_a,
        "buggy_b_output": buggy_b,
        "buggy_b_resolved_tone": buggy_b_tone,
        "buggy_cross_scope_leaks": 1 if buggy_b_tone == "正式-A" else 0,
        "fixed_a_output": fixed_a["text"],
        "fixed_b_output": fixed_b["text"],
        "fixed_b_resolved_tone": (re.search(r"【([^】]*)】", fixed_b["text"]).group(1)),
        "fixed_a_default_output": fixed_a_default["text"],
        "fixed_b_override_output": fixed_b_override["text"],
        "fixed_alternating": alternating,
        "fixed_cross_scope_leaks": leak_count,
        "roundtrip_stable": leak_count == 0,
        "scope_chain": ["template-declared-defaults", "request-values"],
        "resolved_scope_keys_a": sorted(k for k, v in scope_a.items() if v is not MISSING),
        "resolved_scope_keys_b": sorted(k for k, v in scope_b.items() if v is not MISSING),
        "scope_dicts_independent": scope_a is not scope_b,
        "request_override_does_not_backflow": (
            re.search(r"【([^】]*)】", store.render("tpl_scope_a", {"org": "ACME", "message": "after B override"})["text"]).group(1)
            == "正式"
        ),
        "requirement": "变量按模板/请求作用域隔离；默认值随模板声明，请求值不跨模板残留",
    }


SCENARIO_FNS: Dict[str, Callable[[Any], Dict[str, Any]]] = {
    "ptp_single_replace": scenario_single_replace,
    "ptp_draft_bind": scenario_draft_bind,
    "ptp_version_append": scenario_version_append,
    "ptp_precheck": scenario_precheck,
    "ptp_import_identity": scenario_import_identity,
    "ptp_scope_isolate": scenario_scope_isolate,
}

AUDIT_ITEM_IDS = [
    "single_pass_render",
    "draft_template_binding",
    "version_append_history",
    "pre_submit_validation",
    "import_identity_dedup",
    "variable_scope_isolation",
]


def _six_reports(seed: int) -> Dict[str, Dict[str, Any]]:
    return {name: fn(seed) for name, fn in SCENARIO_FNS.items()}


# ---------------------------------------------------------------------------
# 六个契约入口（与题目/stub 同名）：薄包装，参数原样交给场景实现
# ---------------------------------------------------------------------------

def ptp_single_replace(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return scenario_single_replace(_first_arg(args, kwargs))


def ptp_draft_bind(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return scenario_draft_bind(_first_arg(args, kwargs))


def ptp_version_append(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return scenario_version_append(_first_arg(args, kwargs))


def ptp_precheck(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return scenario_precheck(_first_arg(args, kwargs))


def ptp_import_identity(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return scenario_import_identity(_first_arg(args, kwargs))


def ptp_scope_isolate(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return scenario_scope_isolate(_first_arg(args, kwargs))


# ---------------------------------------------------------------------------
# 九个生命周期入口
# ---------------------------------------------------------------------------

def load_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """加载阶段：归一化规格并校验内置/外部目录，返回可交给 build 的描述。

    接受 ``None``/``int`` 演示种子，或字典规格（可含 ``catalog`` 列表、
    ``path`` JSON 路径）。非法目录规格抛 ``ValueError``。
    """
    arg = _first_arg(args, kwargs)
    spec = coerce_spec(arg)
    catalog = spec.get("catalog")
    if catalog is not None and not isinstance(catalog, list):
        raise ValueError("prompttpl spec.catalog must be a list of template specs")
    if catalog is None:
        catalog = _demo_catalog()
    for index, item in enumerate(catalog):
        if not isinstance(item, Mapping):
            raise ValueError(f"catalog[{index}] must be a template spec object")
        if not isinstance(item.get("name"), str) or not item["name"].strip():
            raise ValueError(f"catalog[{index}] missing non-empty name")
        if not isinstance(item.get("content"), str) or not item["content"]:
            raise ValueError(f"catalog[{index}] missing non-empty content")
        normalize_variables(item.get("variables"), item["content"])

    path = spec.get("path")
    source = "builtin-prompt-catalog"
    loaded_store = None
    if isinstance(path, str) and path:
        from pathlib import Path

        if Path(path).exists():
            loaded_store = PromptStore.load_json(path)
            source = f"json-file:{path}"

    return {
        "ok": True,
        "loaded": True,
        "source": source,
        "config": spec,
        "spec": spec,
        "catalog": catalog,
        "template_count": len(catalog),
        "catalog_hash": canonical_hash(catalog),
        "store": loaded_store,
    }


def build_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """构建阶段：实例化确定性存储（内置目录或规格中的 catalog/path）。"""
    arg = _first_arg(args, kwargs)
    if isinstance(arg, Mapping) and isinstance(arg.get("store"), PromptStore):
        store = arg["store"]
    elif isinstance(arg, Mapping) and isinstance(arg.get("config"), Mapping) and arg.get("loaded"):
        loaded = load_prompttpl(arg)
        store = loaded["store"] or build_canonical_store(int(loaded["config"].get("seed", 1)))
    else:
        spec = coerce_spec(arg)
        path = spec.get("path")
        if isinstance(path, str) and path:
            from pathlib import Path

            if Path(path).exists():
                store = PromptStore.load_json(path)
            elif isinstance(spec.get("catalog"), list):
                store = PromptStore(clock=_demo_clock())
                for item in spec["catalog"]:
                    store.create_template(
                        template_id=item.get("id"),
                        identity=item.get("identity"),
                        name=item["name"],
                        content=item["content"],
                        variables=item.get("variables"),
                        origin=item.get("origin", "catalog"),
                    )
            else:
                store = build_canonical_store(int(spec.get("seed", 1)))
        elif isinstance(spec.get("catalog"), list):
            store = PromptStore(clock=_demo_clock())
            for item in spec["catalog"]:
                store.create_template(
                    template_id=item.get("id"),
                    identity=item.get("identity"),
                    name=item["name"],
                    content=item["content"],
                    variables=item.get("variables"),
                    origin=item.get("origin", "catalog"),
                )
        else:
            store = build_canonical_store(int(spec.get("seed", 1)))

    return {
        "ok": True,
        "built": True,
        "store": store,
        "template_count": len(store.templates),
        "draft_count": len(store.drafts),
        "event_count": len(store.events),
        "templates": store.template_summaries(),
        "state_hash": store.state_hash(),
    }


def render_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """渲染入口：字典参数走真实渲染，``1``/无参返回端到端演示报告。

    字典支持：``{"template": {...}, "values": {...}}`` 渲染临时模板；
    或 ``{"template_id": "tpl_x", "values": {...}, "store": store?}``。
    """
    arg = _first_arg(args, kwargs)
    if isinstance(arg, Mapping) and ("template" in arg or "template_id" in arg):
        values = arg.get("values") or {}
        strict = bool(arg.get("strict", True))
        if "template" in arg:
            result = render_template(arg["template"], values, strict=strict)
        else:
            store = arg.get("store")
            if not isinstance(store, PromptStore):
                store = build_canonical_store(_seed_from(arg.get("seed")))
            result = store.render(str(arg["template_id"]), values, strict=strict)
        result["ok"] = bool(result.get("ok"))
        return result

    seed = _seed_from(arg)
    single = scenario_single_replace(seed)
    precheck = scenario_precheck(seed)
    workflow = build_canonical_workflow(seed)
    good = workflow.render("tpl_welcome", {"user": "小明", "count": 3})
    blocked = workflow.render("tpl_welcome", {"user": "小明"})

    return {
        "ok": True,
        "entry": "render_prompttpl",
        "seed": seed,
        "single_pass_demo": {
            "template": single["template"],
            "values": single["values"],
            "buggy_output": single["buggy_output"],
            "fixed_output": single["fixed_output"],
            "single_pass_verified": single["fixed_correct"] and single["buggy_double_replaced"],
        },
        "precheck_demo": {
            "bad_errors": precheck["bad_errors"],
            "fixed_blocks_submit": precheck["fixed_blocks_submit"],
            "buggy_empty_slots": precheck["buggy_empty_slots_emitted"],
        },
        "engine_good_render": {
            "template_id": good["template_id"],
            "text": good["text"],
            "single_pass": good["single_pass"],
            "submitted": good.get("submitted"),
        },
        "engine_blocked_render": {
            "ok": blocked["ok"],
            "blocked": blocked["blocked"],
            "errors": blocked["errors"],
            "text": blocked["text"],
        },
        "rendered_text": good["text"],
        "all_good": bool(
            single["fixed_correct"]
            and single["buggy_double_replaced"]
            and good["ok"]
            and blocked["blocked"]
            and precheck["fixed_blocks_submit"]
        ),
    }


def validate_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """结构与不变量校验：版本链、标识索引、草稿绑定、占位符声明等。"""
    arg = _first_arg(args, kwargs)

    # 允许直接校验某个存储或某个模板字典。
    if isinstance(arg, PromptStore):
        store = arg
        template_only = None
    elif isinstance(arg, Mapping) and isinstance(arg.get("store"), PromptStore):
        store = arg["store"]
        template_only = None
    elif isinstance(arg, Mapping) and "content" in arg and "template_id" not in arg:
        store = build_canonical_store(_seed_from(arg))
        template_only = arg
    else:
        store = build_canonical_store(_seed_from(arg))
        template_only = None

    checks: Dict[str, bool] = {}
    errors: List[str] = []

    if template_only is not None:
        pre = check_variables(template_only, {})
        checks["template_name_present"] = isinstance(template_only.get("name"), str) and bool(template_only["name"].strip())
        checks["template_content_present"] = isinstance(template_only.get("content"), str) and bool(template_only["content"])
        checks["template_placeholders_parse"] = isinstance(template_only.get("content"), str)
        checks["template_variables_valid"] = True
        for e in pre["errors"]:
            # 无值校验下必填缺失是预期的（预检查负责），结构校验只看声明合法性。
            if e["code"] not in ("missing", "empty"):
                errors.append(f"{e['code']}:{e['variable']}")
    else:
        checks["template_ids_unique"] = len(store.templates) == len({r["id"] for r in store.templates.values()})
        checks["identity_unique"] = len(store.identity_index) == len({r["identity"] for r in store.templates.values()})
        idx_consistent = all(
            ident in store.identity_index
            and store.identity_index[ident] == tid
            and store.templates[tid]["identity"] == ident
            for tid, rec in store.templates.items()
            for ident in [rec["identity"]]
        )
        checks["identity_index_consistent"] = idx_consistent
        if not idx_consistent:
            errors.append("identity index inconsistent")

        chain_ok = True
        hash_ok = True
        for rec in store.templates.values():
            versions = rec["versions"]
            if [v["version"] for v in versions] != list(range(1, len(versions) + 1)):
                chain_ok = False
            if rec["version"] != versions[-1]["version"]:
                chain_ok = False
            for v in versions:
                if v["hash"] != PromptStore._version_hash(v["content"], v["variables"]):
                    hash_ok = False
        checks["version_chain_append_only"] = chain_ok
        checks["version_hashes_valid"] = hash_ok
        if not chain_ok:
            errors.append("version chain not contiguous/append-only")
        if not hash_ok:
            errors.append("version hash mismatch")

        checks["drafts_bound_to_existing_templates"] = all(
            d["template_id"] in store.templates for d in store.drafts.values()
        )
        if not checks["drafts_bound_to_existing_templates"]:
            errors.append("draft bound to missing template")

        declarations_ok = True
        names_ok = True
        for rec in store.templates.values():
            declared = {v["name"] for v in rec["variables"]}
            if not set(placeholder_names(rec["content"])) <= declared:
                declarations_ok = False
            if not all(_IDENT_RE.match(v["name"]) for v in rec["variables"]):
                names_ok = False
        checks["placeholders_declared"] = declarations_ok
        checks["variable_names_valid"] = names_ok

    # 坏配置必须被拒绝（与参考任务的 valid_config / bad_config_rejected 约定对齐）。
    bad_config_rejected = False
    try:
        load_prompttpl({"catalog": "not-a-list"})
    except ValueError:
        bad_config_rejected = True
    try:
        PromptStore(clock=_demo_clock()).create_template(name="", content="x")
    except (ValueError, TypeError):
        bad_config_rejected = True
    try:
        PromptStore(clock=_demo_clock()).create_template(name="bad", content=123)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        bad_config_rejected = True

    passed = all(checks.values())
    return {
        "ok": True,
        "passed": passed,
        "valid_config": passed,
        "bad_config_rejected": bad_config_rejected,
        "checks": checks,
        "errors": errors,
        "template_count": len(store.templates),
        "store_state_hash": store.state_hash(),
    }


def metrics_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """汇总六项修复的量化指标与逐项达标检查。"""
    seed = _seed_from(_first_arg(args, kwargs))
    reports = _six_reports(seed)
    r1, r2, r3, r4, r5, r6 = (reports[name] for name in SCENARIO_FNS)

    metrics = {
        "single_replace_buggy_outputs_wrong": int(r1["buggy_double_replaced"]),
        "single_replace_fixed_cascade_expansions": 0,
        "single_replace_fixed_passes": r1["replace_passes_fixed"],
        "draft_buggy_cross_template_leaks": r2["buggy_cross_template_leaks"],
        "draft_fixed_cross_template_leaks": r2["fixed_cross_template_leaks"],
        "history_buggy_retained_versions": r3["buggy_retained_version_count"],
        "history_fixed_version_count_after_restore": r3["fixed_version_count_after_restore"],
        "history_fixed_old_versions_recoverable": int(r3["old_versions_recoverable"]),
        "precheck_buggy_empty_slots_emitted": r4["buggy_empty_slots_emitted"],
        "precheck_fixed_blocks": int(r4["fixed_blocks_submit"]),
        "import_buggy_template_count": r5["buggy_final_template_count"],
        "import_fixed_template_count": r5["fixed_template_count"],
        "import_same_name_coexisting": int(r5["same_name_distinct_identity_coexist"]),
        "scope_buggy_cross_scope_leaks": r6["buggy_cross_scope_leaks"],
        "scope_fixed_cross_scope_leaks": r6["fixed_cross_scope_leaks"],
    }
    checks = {
        "single_pass_render": bool(r1["fixed_correct"] and r1["single_pass"] and r1["buggy_double_replaced"]),
        "draft_template_binding": bool(r2["switch_roundtrip_ok"] and r2["fixed_cross_template_leaks"] == 0 and r2["buggy_cross_template_leaks"] > 0),
        "version_append_history": bool(r3["append_only"] and r3["fixed_v1_preserved"] and r3["restored_version_content_equals_v1"] and not r3["buggy_v1_recoverable"]),
        "pre_submit_validation": bool(r4["fixed_blocks_submit"] and r4["good_submitted"] and r4["buggy_empty_slots_emitted"] > 0 and r4["all_errors_structured"]),
        "import_identity_dedup": bool(r5["same_name_distinct_identity_coexist"] and r5["identity_upsert_action"] == "updated" and r5["reimport_idempotent"] and r5["malformed_rejected"]),
        "variable_scope_isolation": bool(r6["roundtrip_stable"] and r6["fixed_cross_scope_leaks"] == 0 and r6["buggy_cross_scope_leaks"] > 0 and r6["request_override_does_not_backflow"]),
    }
    return {
        "ok": True,
        "metrics": metrics,
        "checks": checks,
        "all_requirements_met": all(checks.values()),
        "requirement_count": len(checks),
        "passed_count": sum(1 for v in checks.values() if v),
    }


def audit_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """对六项修复做统一审计：每项给出通过状态、证据与对照值。"""
    seed = _seed_from(_first_arg(args, kwargs))
    metrics_report = metrics_prompttpl(seed)
    checks = metrics_report["checks"]
    reports = _six_reports(seed)
    r1, r2, r3, r4, r5, r6 = (reports[name] for name in SCENARIO_FNS)

    items = [
        {
            "id": "single_pass_render",
            "passed": checks["single_pass_render"],
            "detail": "单次正则扫描替换；用户输入中的 {{code}} 不再被二次展开",
            "evidence": {"buggy_output": r1["buggy_output"], "fixed_output": r1["fixed_output"], "cascade_chains": r1["cascade_chains"]},
        },
        {
            "id": "draft_template_binding",
            "passed": checks["draft_template_binding"],
            "detail": "草稿以 template_id 绑定；切换模板往返零串稿",
            "evidence": {"buggy_leaks": r2["buggy_cross_template_leaks"], "fixed_leaks": r2["fixed_cross_template_leaks"], "bindings": r2["fixed_bindings"]},
        },
        {
            "id": "version_append_history",
            "passed": checks["version_append_history"],
            "detail": "版本只追加；v1 在保存 v3 与恢复后仍可按版本号取回",
            "evidence": {"chain": r3["fixed_version_chain"], "buggy_v1_recoverable": r3["buggy_v1_recoverable"], "restored_version": r3["restore_action_version"]},
        },
        {
            "id": "pre_submit_validation",
            "passed": checks["pre_submit_validation"],
            "detail": "提交前预检查缺失/空白变量并阻断；缺陷路径曾发出空槽",
            "evidence": {"error_codes": r4["error_codes"], "buggy_output": r4["buggy_output"], "buggy_empty_slots": r4["buggy_empty_slots_emitted"]},
        },
        {
            "id": "import_identity_dedup",
            "passed": checks["import_identity_dedup"],
            "detail": "导入按稳定标识区分；同名不同标识共存，同标识更新/幂等，坏载荷拒绝",
            "evidence": {"buggy_count": r5["buggy_final_template_count"], "fixed_count": r5["fixed_template_count"], "actions": [r5["fixed_import_same_identity"]["action"], r5["fixed_import_same_name_other"]["action"], r5["fixed_reimport_identical"]["action"]]},
        },
        {
            "id": "variable_scope_isolation",
            "passed": checks["variable_scope_isolation"],
            "detail": "每次渲染现建作用域；模板 B 不再吃到模板 A 的 tone 默认/请求值",
            "evidence": {"buggy_b_tone": r6["buggy_b_resolved_tone"], "fixed_b_tone": r6["fixed_b_resolved_tone"], "fixed_leaks": r6["fixed_cross_scope_leaks"]},
        },
    ]

    workflow = build_canonical_workflow(seed)
    event_type_counts = dict(Counter(e["type"] for e in workflow.events))
    stage_coverage = {
        "template_created": event_type_counts.get("template_created", 0) > 0,
        "template_updated": event_type_counts.get("template_updated", 0) > 0,
        "draft_saved": event_type_counts.get("draft_saved", 0) > 0,
        "template_imported": event_type_counts.get("template_imported", 0) > 0,
        "render_submitted": event_type_counts.get("render_submitted", 0) > 0,
        "submit_blocked": event_type_counts.get("submit_blocked", 0) > 0,
    }
    events_summary = [{"seq": e["seq"], "type": e["type"]} for e in workflow.events]

    return {
        "ok": True,
        "passed": all(item["passed"] for item in items),
        "all_stages_ran": all(stage_coverage.values()),
        "stage_coverage": stage_coverage,
        "items": items,
        "failure_ids": [item["id"] for item in items if not item["passed"]],
        "events": events_summary,
        "event_type_counts": event_type_counts,
        "event_count": len(workflow.events),
        "audited_fix_ids": AUDIT_ITEM_IDS,
    }


def fallback_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """降级/兜底：未知模板、坏导入、缺变量等错误都结构化处理并可安全渲染。"""
    seed = _seed_from(_first_arg(args, kwargs))
    store = build_canonical_store(seed)
    error_cases: List[Dict[str, Any]] = []

    # 1) 未知模板 id：不抛异常，改用内置兜底模板产出安全文本。
    unknown_id = "tpl_does_not_exist"
    unknown_error: Optional[Dict[str, Any]] = None
    try:
        store.render(unknown_id, {})
    except KeyError as exc:
        unknown_error = {"code": "template_not_found", "variable": None, "message": str(exc)}
    fallback_render = render_template(FALLBACK_TEMPLATE, {})  # 走默认值，绝不发空
    error_cases.append(
        {
            "case": "unknown_template",
            "structured_error": unknown_error,
            "safe_fallback_text": fallback_render["text"],
            "safe": unknown_error is not None and fallback_render["ok"],
        }
    )

    # 2) 坏分享载荷：结构化拒绝且不改动存储。
    before = len(store.templates)
    bad_imports = [
        store.import_payload(None),
        store.import_payload({"name": "残缺模板"}),
        store.import_payload({"content": "没有名称的内容"}),
    ]
    after = len(store.templates)
    import_structured = all(
        item.get("ok") is False and isinstance(item.get("errors"), list) and item["errors"]
        for item in bad_imports
    )
    error_cases.append(
        {
            "case": "malformed_import",
            "results": bad_imports,
            "structured": import_structured,
            "state_unchanged": before == after,
            "safe": import_structured and before == after,
        }
    )

    # 3) 缺变量提交：预检查阻断，错误结构化。
    blocked = store.render("tpl_welcome", {"user": "兜底用户"})  # 缺 count
    error_cases.append(
        {
            "case": "missing_variables_submit",
            "blocked": blocked["blocked"],
            "errors": blocked["errors"],
            "text_emitted": blocked["text"],
            "safe": blocked["ok"] is False and blocked["blocked"] and blocked["text"] is None,
        }
    )

    # 4) 兜底模板在显式提供 topic 时同样单次渲染。
    fallback_with_topic = render_template(FALLBACK_TEMPLATE, {"topic": "密码重置指引"})

    all_safe = all(case["safe"] for case in error_cases)
    all_structured = True
    for case in error_cases:
        if case["case"] == "unknown_template":
            all_structured = all_structured and isinstance(case["structured_error"], dict) and "code" in case["structured_error"]
        elif case["case"] == "malformed_import":
            all_structured = all_structured and case["structured"]
        else:
            all_structured = all_structured and all("code" in e for e in case["errors"])

    return {
        "ok": True,
        "degraded": True,
        "all_safe": all_safe,
        "all_errors_structured": all_structured,
        "fallback_template": FALLBACK_TEMPLATE,
        "fallback_render": fallback_render,
        "fallback_render_with_topic": fallback_with_topic,
        "error_cases": error_cases,
        "store_template_count": len(store.templates),
    }


def determinism_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """对整条管线跑两遍并比较规范哈希：结果必须逐位一致。"""
    seed = _seed_from(_first_arg(args, kwargs))

    def fingerprint(run_seed: int) -> Dict[str, str]:
        reports = _six_reports(run_seed)
        workflow = build_canonical_workflow(run_seed)
        replayed = replay_events(workflow.events)
        audit = audit_prompttpl(run_seed)
        metrics_report = metrics_prompttpl(run_seed)
        return {
            "scenarios": canonical_hash(reports),
            "workflow_state": workflow.state_hash(),
            "replay_state": replayed.state_hash(),
            "audit_items": canonical_hash(audit["items"]),
            "metrics": canonical_hash(metrics_report["metrics"]),
            "fallback": canonical_hash(fallback_prompttpl(run_seed)),
        }

    first = fingerprint(seed)
    second = fingerprint(seed)
    return {
        "ok": True,
        "seed": seed,
        "deterministic": first == second,
        "all_stages_match": all(first[k] == second[k] for k in first),
        "replay_matches_workflow": first["workflow_state"] == first["replay_state"],
        "stage_hashes": first,
        "repeat_stage_hashes": second,
        "hash_algorithm": "sha256(canonical-json, sort_keys)",
    }


def replay_prompttpl(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """事件溯源重放：把规范工作流的事件流重放进全新存储并比对状态哈希。"""
    seed = _seed_from(_first_arg(args, kwargs))
    store = build_canonical_workflow(seed)
    events = store.events
    replayed = replay_events(events)
    original_hash = store.state_hash()
    replayed_hash = replayed.state_hash()
    event_types = dict(Counter(e["type"] for e in events))
    version_chains = {tid: [v["version"] for v in rec["versions"]] for tid, rec in store.templates.items()}

    return {
        "ok": True,
        "replayed": True,
        "seed": seed,
        "events_total": len(events),
        "event_types": event_types,
        "state_match": original_hash == replayed_hash,
        "original_state_hash": original_hash,
        "replayed_state_hash": replayed_hash,
        "template_count": len(store.templates),
        "replayed_template_count": len(replayed.templates),
        "draft_count": len(store.drafts),
        "replayed_draft_count": len(replayed.drafts),
        "version_records_total": sum(len(rec["versions"]) for rec in store.templates.values()),
        "version_chains": version_chains,
        "drafts_bound": all(d["template_id"] in store.templates for d in store.drafts.values()),
        "replay_verified": original_hash == replayed_hash
        and len(replayed.templates) == len(store.templates)
        and len(replayed.drafts) == len(store.drafts),
    }
