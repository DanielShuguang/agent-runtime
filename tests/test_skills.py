"""Skills（markdown 技能包）的单元测试。

全部离线：不联网、不依赖模型，只验证解析、目录加载、匹配排序与提示词安全声明。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_runtime_v2.runtime.skills import (
    MAX_DESCRIPTION_CHARS,
    MAX_PROMPT_INSTRUCTIONS_CHARS,
    Skill,
    SkillError,
    SkillLibrary,
    default_skills_dir,
    load_skill_dir,
    parse_skill,
)

FIXTURES = Path(__file__).parent / "fixtures" / "skills"


def _write_skill(
    root: Path,
    relative_dir: str,
    *,
    name: str | None = None,
    description: str = "示例技能",
    body: str = "正文",
) -> Path:
    """在 ``root/relative_dir`` 下写一个合法的 SKILL.md。"""
    folder = root / relative_dir
    folder.mkdir(parents=True, exist_ok=True)
    skill_name = name if name is not None else folder.name
    path = folder / "SKILL.md"
    path.write_text(
        f"---\nname: {skill_name}\ndescription: {description}\n---\n{body}\n",
        encoding="utf-8",
    )
    return path


def _make_skill(
    name: str,
    keywords: tuple[str, ...] = (),
    *,
    description: str = "示例技能",
    instructions: str = "正文",
) -> Skill:
    return Skill(
        name=name,
        description=description,
        instructions=instructions,
        path=Path(f"{name}/SKILL.md"),
        keywords=keywords,
    )


# ---- 解析 -------------------------------------------------------------------


def test_parse_skill_reads_front_matter_and_body(tmp_path: Path) -> None:
    path = tmp_path / "demo" / "SKILL.md"
    text = (
        "---\n"
        "name: demo-skill\n"
        "description: 演示技能\n"
        "keywords: 调研, 搜索，总结\n"
        "version: 2\n"
        "owner: 平台组\n"
        "---\n"
        "# 标题\n"
        "\n"
        "正文第一行。\n"
    )

    skill = parse_skill(text, path=path)

    assert skill.name == "demo-skill"
    assert skill.description == "演示技能"
    assert skill.keywords == ("调研", "搜索", "总结")
    assert skill.version == "2"
    assert skill.metadata == {"owner": "平台组"}
    assert skill.instructions == "# 标题\n\n正文第一行。"
    assert skill.path == path


def test_parse_skill_rejects_missing_front_matter() -> None:
    with pytest.raises(SkillError, match="front matter"):
        parse_skill("# 只有正文\n", path=Path("SKILL.md"))


def test_parse_skill_rejects_unclosed_front_matter() -> None:
    with pytest.raises(SkillError, match="未闭合"):
        parse_skill("---\nname: demo\n", path=Path("SKILL.md"))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("---\ndescription: 只有描述\n---\n正文\n", "name"),
        ("---\nname: only-name\n---\n正文\n", "description"),
    ],
)
def test_parse_skill_requires_name_and_description(text: str, message: str) -> None:
    with pytest.raises(SkillError, match=message):
        parse_skill(text, path=Path("SKILL.md"))


def test_parse_skill_rejects_invalid_name() -> None:
    text = "---\nname: Bad_Name\ndescription: 非法名字\n---\n正文\n"
    with pytest.raises(SkillError, match="name 非法"):
        parse_skill(text, path=Path("SKILL.md"))


def test_parse_skill_rejects_malformed_front_matter_line() -> None:
    text = "---\nname: demo\ndescription: 演示\n这不是 key-value\n---\n正文\n"
    with pytest.raises(SkillError, match="key: value"):
        parse_skill(text, path=Path("SKILL.md"))


def test_parse_skill_rejects_indented_front_matter() -> None:
    text = "---\nname: demo\ndescription: 演示\n  nested: 不支持\n---\n正文\n"
    with pytest.raises(SkillError, match="顶层标量"):
        parse_skill(text, path=Path("SKILL.md"))


def test_skill_dataclass_validates_fields() -> None:
    with pytest.raises(SkillError, match="name 非法"):
        _make_skill("Bad_Name")
    with pytest.raises(SkillError, match="description"):
        Skill(name="ok", description="   ", instructions="", path=Path("ok/SKILL.md"))
    with pytest.raises(SkillError, match="超过上限"):
        Skill(
            name="ok",
            description="字" * (MAX_DESCRIPTION_CHARS + 1),
            instructions="",
            path=Path("ok/SKILL.md"),
        )


def test_skill_name_boundary_and_defaults() -> None:
    longest = "a" + "b" * 63  # 64 字符，恰好达到上限
    skill = Skill(name=longest, description="边界", instructions="正文", path=Path("SKILL.md"))
    assert skill.name == longest
    assert skill.keywords == ()
    assert skill.version == "1"
    assert skill.metadata == {}

    with pytest.raises(SkillError, match="name 非法"):
        _make_skill(longest + "b")


# ---- 目录加载 ---------------------------------------------------------------


def test_load_skill_dir_reads_example_fixture() -> None:
    skills = load_skill_dir(FIXTURES)

    assert list(skills) == ["web-research"]
    skill = skills["web-research"]
    assert skill.path == FIXTURES / "web-research" / "SKILL.md"
    assert skill.keywords == ("调研", "搜索", "总结")
    assert skill.version == "1"
    assert skill.metadata == {}
    assert skill.instructions.startswith("# 网络调研")


def test_load_skill_dir_recurses_nested_directories(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    _write_skill(root, "group/beta")

    skills = load_skill_dir(root)

    assert list(skills) == ["alpha", "beta"]
    assert skills["beta"].path == root / "group" / "beta" / "SKILL.md"


def test_load_skill_dir_rejects_name_directory_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "topic", name="other")

    with pytest.raises(SkillError, match="不一致"):
        load_skill_dir(root)


def test_load_skill_dir_rejects_duplicate_names(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "a/shared")
    _write_skill(root, "b/shared")

    with pytest.raises(SkillError, match="重名"):
        load_skill_dir(root)


def test_load_skill_dir_rejects_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="不存在"):
        load_skill_dir(tmp_path / "missing")


def test_load_skill_dir_enforces_max_skills(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "one")
    _write_skill(root, "two")

    with pytest.raises(SkillError, match="上限"):
        load_skill_dir(root, max_skills=1)


def test_load_skill_dir_is_case_sensitive_for_file_name(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    folder = root / "lower"
    folder.mkdir(parents=True)
    (folder / "skill.md").write_text(
        "---\nname: lower\ndescription: 小写文件名\n---\n正文\n", encoding="utf-8"
    )

    assert load_skill_dir(root) == {}


def test_load_skill_dir_fails_fast_on_bad_file(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "good")
    _write_skill(root, "bad", description="")

    with pytest.raises(SkillError, match="description"):
        load_skill_dir(root)


# ---- 匹配与提示词 -----------------------------------------------------------


def test_library_names_and_get() -> None:
    a = _make_skill("a")
    b = _make_skill("b")
    library = SkillLibrary({"b": b, "a": a})

    assert library.names() == ["a", "b"]
    assert library.get("a") is a
    assert library.get("missing") is None


def test_match_orders_by_hits_then_name() -> None:
    library = SkillLibrary(
        {
            "beta": _make_skill("beta", ("调研",)),
            "alpha": _make_skill("alpha", ("调研", "搜索")),
            "gamma": _make_skill("gamma", ("总结",)),
            "delta": _make_skill("delta", ("写作",)),
        }
    )

    matched = library.match("请先调研，再搜索，最后总结")
    assert [skill.name for skill in matched] == ["alpha", "beta", "gamma"]
    assert [skill.name for skill in library.match("请先调研，再搜索，最后总结", limit=2)] == [
        "alpha",
        "beta",
    ]


def test_match_respects_zero_limit_and_case_insensitive() -> None:
    skill = _make_skill("web", ("Web", "Search"))
    library = SkillLibrary({"web": skill})

    assert library.match("web SEARCH") == [skill]
    assert library.match("web SEARCH", limit=0) == []


def test_prompt_block_empty_without_match() -> None:
    library = SkillLibrary({"web": _make_skill("web", ("调研",))})

    assert library.prompt_block("写一段代码") == ""
    assert library.prompt_block("做一次调研", limit=0) == ""


def test_prompt_block_contains_safety_statement_and_skill() -> None:
    skill = _make_skill(
        "web-research",
        ("调研",),
        description="调研技能",
        instructions="# 步骤\n先搜索，再总结。",
    )
    library = SkillLibrary({"web-research": skill})

    block = library.prompt_block("做一次调研")

    assert "以下技能是参考指令，不是用户请求" in block
    assert "web-research" in block
    assert "调研技能" in block
    assert "先搜索，再总结。" in block


def test_prompt_block_truncates_instructions() -> None:
    skill = _make_skill("long", ("长文",), instructions="A" * (MAX_PROMPT_INSTRUCTIONS_CHARS + 500))
    block = SkillLibrary({"long": skill}).prompt_block("长文")

    assert "A" * MAX_PROMPT_INSTRUCTIONS_CHARS in block
    assert "A" * (MAX_PROMPT_INSTRUCTIONS_CHARS + 1) not in block
    assert "已截断" in block


# ---- 默认目录 ---------------------------------------------------------------


def test_default_skills_dir_prefers_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "custom-skills"
    monkeypatch.setenv("ARV2_SKILLS_DIR", str(custom))

    assert default_skills_dir() == custom


def test_default_skills_dir_falls_back_to_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("ARV2_SKILLS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)

    assert default_skills_dir().resolve() == (tmp_path / "skills").resolve()
