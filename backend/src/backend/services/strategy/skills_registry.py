"""战略层 Skills 注册表与 Markdown 加载器。

支持：
- 内置技能目录（`backend/services/strategy/skills/*/SKILL.md`）+ 可选外部覆盖目录
  （`GB_STRATEGY_SKILLS_DIR` 环境变量或构造参数）；
- 轻量 YAML frontmatter 解析（零额外第三方依赖）；
- 两类加载模式：
  - `always`：作为常驻分析框架注入战略层 system prompt 稳定前缀（兼顾 Prompt Cache）；
  - `on_demand`：仅把精简目录放进提示词，由 AI 在 ReAct 循环中按需调 `load_skill` 加载正文；
- 按品种/周期过滤与每次复盘热加载（改 `SKILL.md` 无需重建镜像即可生效）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_SKILLS_DIR",
    "StrategySkill",
    "StrategySkillRegistry",
    "parse_skill_markdown",
]

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"

_SYMBOL_ALIASES: dict[str, tuple[str, ...]] = {
    "GOLD": ("GOLD", "XAU", "XAUUSD"),
    "XAUUSD": ("GOLD", "XAU", "XAUUSD"),
    "SILVER": ("SILVER", "XAG", "XAGUSD"),
    "XAGUSD": ("SILVER", "XAG", "XAGUSD"),
    "US100": ("US100", "NAS100", "USTEC", "NDX", "NASDAQ", "US100CASH"),
    "US100CASH": ("US100", "NAS100", "USTEC", "NDX", "NASDAQ", "US100CASH"),
    "NAS100": ("US100", "NAS100", "USTEC", "NDX", "NASDAQ", "US100CASH"),
    "US30": ("US30", "DJ30", "WS30", "DJI"),
    "US500": ("US500", "SPX500", "SP500", "SPX"),
    "DE40": ("DE40", "GER40", "DAX40", "GER30"),
    "USOIL": ("USOIL", "WTI", "USOILCASH", "XTI", "XTIUSD"),
    "WTI": ("USOIL", "WTI", "USOILCASH", "XTI", "XTIUSD"),
    "UKOIL": ("UKOIL", "BRENT", "UKOILCASH", "XBR", "XBRUSD"),
    "BRENT": ("UKOIL", "BRENT", "UKOILCASH", "XBR", "XBRUSD"),
    "BTCUSD": ("BTCUSD", "BTC", "XBTUSD"),
    "GBPJPY": ("GBPJPY",),
    "EURJPY": ("EURJPY",),
    "USDJPY": ("USDJPY",),
    "EURUSD": ("EURUSD",),
    "GBPUSD": ("GBPUSD",),
    "USDCAD": ("USDCAD",),
    "AUDUSD": ("AUDUSD",),
}


@dataclass(frozen=True)
class StrategySkill:
    """单个战略分析 Skill 定义。"""

    name: str
    description: str
    mode: str  # "always" | "on_demand"
    tools: tuple[str, ...]
    symbols: tuple[str, ...]
    timeframes: tuple[str, ...]
    enabled: bool
    priority: int
    body: str
    source_path: str


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    lowered = val.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if val.lstrip("-").isdigit():
        return int(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [str(_parse_scalar(part)) for part in inner.split(",") if part.strip()]
    return val


def _parse_frontmatter(raw_header: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw_line in raw_header.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            meta.setdefault(current_list_key, []).append(str(_parse_scalar(stripped[2:])))
            continue
        current_list_key = None
        if ":" not in raw_line:
            continue
        key, rest = raw_line.split(":", 1)
        key = key.strip()
        rest_stripped = rest.strip()
        if not rest_stripped:
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_scalar(rest_stripped)
    return meta


def _as_str_tuple(raw: Any, *, upper: bool = False) -> tuple[str, ...]:
    if raw is None:
        return ()
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, (list, tuple)) else []
    cleaned = [str(item).strip() for item in items if str(item).strip()]
    return tuple(item.upper() if upper else item for item in cleaned)


def parse_skill_markdown(text: str, *, fallback_name: str, source_path: str = "") -> StrategySkill:
    """解析带 YAML frontmatter 的 `SKILL.md` 文件。"""
    normalized = text.lstrip("\ufeff")
    meta: dict[str, Any] = {}
    body = normalized.strip()

    if normalized.startswith("---"):
        lines = normalized.splitlines()
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            meta = _parse_frontmatter("\n".join(lines[1:end_idx]))
            body = "\n".join(lines[end_idx + 1 :]).strip()

    name = str(meta.get("name") or fallback_name).strip()
    description = str(meta.get("description") or "").strip()
    raw_mode = str(meta.get("mode") or "on_demand").strip().lower()
    mode = "always" if raw_mode == "always" else "on_demand"
    enabled = bool(meta.get("enabled", True))
    priority_raw = meta.get("priority", 100)
    priority = int(priority_raw) if isinstance(priority_raw, int) else 100

    return StrategySkill(
        name=name,
        description=description,
        mode=mode,
        tools=_as_str_tuple(meta.get("tools")),
        symbols=_as_str_tuple(meta.get("symbols"), upper=True),
        timeframes=_as_str_tuple(meta.get("timeframes"), upper=True),
        enabled=enabled,
        priority=priority,
        body=body,
        source_path=source_path,
    )


def _symbol_matches(symbol: str, filters: tuple[str, ...]) -> bool:
    if not filters or not symbol:
        return True
    sym_upper = symbol.strip().upper()
    sym_clean = "".join(ch for ch in sym_upper if ch.isalnum())
    for raw_filter in filters:
        f_clean = "".join(ch for ch in raw_filter.upper() if ch.isalnum())
        if not f_clean:
            continue
        aliases = _SYMBOL_ALIASES.get(f_clean, (f_clean,))
        if any(alias in sym_clean for alias in aliases):
            return True
    return False


class StrategySkillRegistry:
    """战略层 Skills 注册表（支持内置目录 + 外部覆盖目录热读取）。"""

    def __init__(
        self,
        *,
        builtin_dir: Path | str | None = None,
        extra_dir: Path | str | None = None,
    ) -> None:
        self._builtin_dir = Path(builtin_dir) if builtin_dir is not None else DEFAULT_SKILLS_DIR
        env_extra = (os.environ.get("GB_STRATEGY_SKILLS_DIR") or "").strip()
        resolved_extra = extra_dir if extra_dir is not None else (env_extra or None)
        self._extra_dir = Path(resolved_extra) if resolved_extra else None

    def _scan_dir(self, directory: Path) -> dict[str, StrategySkill]:
        found: dict[str, StrategySkill] = {}
        if not directory.is_dir():
            return found
        for skill_file in sorted(directory.glob("*/SKILL.md")):
            try:
                raw = skill_file.read_text(encoding="utf-8")
            except OSError:
                continue
            skill = parse_skill_markdown(
                raw,
                fallback_name=skill_file.parent.name,
                source_path=str(skill_file),
            )
            if skill.name:
                found[skill.name] = skill
        return found

    def load_all(self) -> dict[str, StrategySkill]:
        """读取全部 Skill（外部目录同名 Skill 覆盖内置版本）。"""
        skills = self._scan_dir(self._builtin_dir)
        if self._extra_dir is not None:
            skills.update(self._scan_dir(self._extra_dir))
        return skills

    def list_skills(
        self,
        *,
        symbol: str = "",
        timeframe: str = "",
        mode: str | None = None,
        include_disabled: bool = False,
    ) -> list[StrategySkill]:
        tf_upper = timeframe.strip().upper()
        matched: list[StrategySkill] = []
        for skill in self.load_all().values():
            if not include_disabled and not skill.enabled:
                continue
            if mode is not None and skill.mode != mode:
                continue
            if not _symbol_matches(symbol, skill.symbols):
                continue
            if skill.timeframes and tf_upper and tf_upper not in skill.timeframes:
                continue
            matched.append(skill)
        matched.sort(key=lambda s: (s.priority, s.name))
        return matched

    def get_skill(self, name: str) -> StrategySkill | None:
        return self.load_all().get(name.strip())

    def enabled_tool_names(self, *, symbol: str = "", timeframe: str = "") -> list[str]:
        """收集本次复盘生效的所有扩展工具名（含 on_demand 存在时的 load_skill）。"""
        active = self.list_skills(symbol=symbol, timeframe=timeframe)
        names: list[str] = []
        has_on_demand = any(skill.mode == "on_demand" for skill in active)
        if has_on_demand:
            names.append("load_skill")
        for skill in active:
            for tool_name in skill.tools:
                if tool_name not in names:
                    names.append(tool_name)
        return names

    def render_strategic_appendix(self, *, symbol: str = "", timeframe: str = "") -> str:
        """渲染注入 `pi-runtime` systemPrompt 的技能框架与按需目录。"""
        always_skills = self.list_skills(symbol=symbol, timeframe=timeframe, mode="always")
        on_demand_skills = self.list_skills(symbol=symbol, timeframe=timeframe, mode="on_demand")

        sections: list[str] = []
        for skill in always_skills:
            if skill.body:
                sections.append(f"## Skill: {skill.name}\n{skill.body}")

        if on_demand_skills:
            lines = [
                "## Available On-Demand Strategy Skills",
                "Use `load_skill` (can load multiple names in one call, in parallel with their bound scan tools) "
                "when you need deep methodology or supplementary setups:",
            ]
            for skill in on_demand_skills:
                tool_hint = f" | tools: {', '.join(skill.tools)}" if skill.tools else ""
                lines.append(f"- `{skill.name}`: {skill.description}{tool_hint}")
            sections.append("\n".join(lines))

        return "\n\n".join(sections)
