"""长期记忆层测试：事实/会话摘要的读、写、删、隔离与导出。

这些测试不依赖 Restate、网络与模型，只证明"记忆能存取且不会跨租户泄漏"。
"""

from __future__ import annotations

from pathlib import Path

from agent_runtime_v2.audit.db import Database
from agent_runtime_v2.memory.store import MAX_RECALL_LIMIT, Fact, SqliteMemoryStore


def _store(tmp_path: Path) -> SqliteMemoryStore:
    db = Database(f"sqlite:///{tmp_path / 'm.db'}")
    return SqliteMemoryStore(db)


def test_remember_then_recall_returns_full_fact(tmp_path: Path) -> None:
    store = _store(tmp_path)
    fact = Fact(
        key="preferred_language",
        value="中文",
        scope="org",
        source_run_id="run_1",
        source_seq=7,
        confidence=0.75,
        tags=("profile", "language"),
    )
    store.remember("org_1", "u_a", fact)

    facts = store.recall("org_1", "u_a")
    assert facts == [fact]
    assert facts[0].tags == ("profile", "language")
    store.db.close()


def test_same_key_upserts_instead_of_duplicating(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("org_1", "u_a", Fact("timezone", "UTC", tags=("old",)))
    store.remember("org_1", "u_a", Fact("timezone", "Asia/Shanghai", confidence=0.9, tags=("new",)))

    facts = store.recall("org_1", "u_a")
    assert len(facts) == 1
    assert facts[0].value == "Asia/Shanghai"
    assert facts[0].confidence == 0.9
    assert facts[0].tags == ("new",)
    assert store.count("org_1", "u_a") == 1
    store.db.close()


def test_memory_is_isolated_by_user_and_org(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("org_1", "u_a", Fact("lang", "中文"))
    store.remember("org_1", "u_b", Fact("lang", "英文"))
    store.remember("org_2", "u_a", Fact("lang", "日本語"))

    assert [f.value for f in store.recall("org_1", "u_a")] == ["中文"]
    assert [f.value for f in store.recall("org_1", "u_b")] == ["英文"]
    assert [f.value for f in store.recall("org_2", "u_a")] == ["日本語"]
    assert store.recall("org_2", "u_b") == []
    assert store.count("org_2", "u_b") == 0
    store.db.close()


def test_forget_removes_fact(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("org_1", "u_a", Fact("k1", "v1"))
    store.remember("org_1", "u_a", Fact("k2", "v2"))

    store.forget("org_1", "u_a", "k1")
    assert [f.key for f in store.recall("org_1", "u_a")] == ["k2"]
    assert store.count("org_1", "u_a") == 1
    # 删除不存在的键是幂等的
    store.forget("org_1", "u_a", "missing")
    store.db.close()


def test_query_uses_literals_and_filters_by_confidence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("org_1", "u_a", Fact("code_style", "偏好 snake_case", confidence=0.9))
    store.remember("org_1", "u_a", Fact("discount 50%", "五折", confidence=0.5))
    store.remember("org_1", "u_a", Fact("plain key", "普通值", confidence=0.7))

    # % 与 _ 是字面量，不是通配符
    assert [f.key for f in store.recall("org_1", "u_a", query="50%")] == ["discount 50%"]
    assert [f.key for f in store.recall("org_1", "u_a", query="_")] == ["code_style"]
    assert [f.key for f in store.recall("org_1", "u_a", query="%")] == ["discount 50%"]

    # 默认按 confidence DESC 排序
    assert [f.key for f in store.recall("org_1", "u_a")] == [
        "code_style",
        "plain key",
        "discount 50%",
    ]
    assert [f.key for f in store.recall("org_1", "u_a", min_confidence=0.6)] == [
        "code_style",
        "plain key",
    ]
    assert [f.key for f in store.recall("org_1", "u_a", scope="user", query="plain")] == [
        "plain key"
    ]
    assert store.recall("org_1", "u_a", scope="run") == []
    store.db.close()


def test_limit_is_clamped_and_export_is_not_truncated(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for index in range(MAX_RECALL_LIMIT + 1):
        store.remember("org_1", "u_a", Fact(f"k{index:03d}", f"v{index}", confidence=0.5))

    assert len(store.recall("org_1", "u_a", limit=0)) == 1
    assert len(store.recall("org_1", "u_a", limit=-5)) == 1
    assert len(store.recall("org_1", "u_a", limit=10**6)) == MAX_RECALL_LIMIT
    assert len(store.recall("org_1", "u_a", limit=3)) == 3
    # 导出面向"用户数据可导出"，不能被召回上限截断
    assert len(store.export_user("org_1", "u_a")["facts"]) == MAX_RECALL_LIMIT + 1
    store.db.close()


def test_episodes_are_upserted_and_isolated(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember_episode("org_1", "u_a", "run_1", "第一次调研的结论")
    store.remember_episode("org_1", "u_a", "run_2", "第二次调研的结论")
    store.remember_episode("org_1", "u_a", "run_1", "第一次调研的结论（修订）")
    store.remember_episode("org_1", "u_b", "run_9", "别人的摘要")

    episodes = store.recall_episodes("org_1", "u_a")
    assert {item["run_id"] for item in episodes} == {"run_1", "run_2"}
    by_run = {item["run_id"]: item["summary"] for item in episodes}
    assert by_run["run_1"] == "第一次调研的结论（修订）"
    assert [item["summary"] for item in store.recall_episodes("org_1", "u_b")] == ["别人的摘要"]
    assert store.recall_episodes("org_1", "u_c") == []
    store.db.close()


def test_format_for_prompt_empty_truncated_and_limited(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.format_for_prompt("org_1", "u_a") == ""

    long_value = "x" * 400
    store.remember("org_1", "u_a", Fact("k1", long_value, confidence=0.9))
    store.remember("org_1", "u_a", Fact("k2", "短值", confidence=0.8))
    text = store.format_for_prompt("org_1", "u_a")
    assert text.startswith("## ")
    assert "- [user] k1: " in text
    assert "x" * 300 + "…" in text
    assert "x" * 301 not in text
    assert "- [user] k2: 短值" in text

    one = store.format_for_prompt("org_1", "u_a", limit=1)
    assert len(one.splitlines()) == 2
    assert "k1" in one
    store.db.close()


def test_export_user_contains_own_data_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("org_1", "u_a", Fact("k1", "v1", tags=("t1",), confidence=0.8))
    store.remember_episode("org_1", "u_a", "run_1", "摘要一")
    store.remember("org_1", "u_b", Fact("k9", "别人的值"))
    store.remember_episode("org_1", "u_b", "run_9", "别人的摘要")

    exported = store.export_user("org_1", "u_a")
    assert [fact["key"] for fact in exported["facts"]] == ["k1"]
    assert exported["facts"][0]["tags"] == ["t1"]
    assert exported["facts"][0]["confidence"] == 0.8
    assert [item["run_id"] for item in exported["episodes"]] == ["run_1"]
    assert store.export_user("org_2", "u_a") == {"facts": [], "episodes": []}
    store.db.close()


def test_memory_persists_across_reopen(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    first = SqliteMemoryStore(Database(url))
    first.remember("org_1", "u_a", Fact("k1", "v1", tags=("persist",)))
    first.remember_episode("org_1", "u_a", "run_1", "摘要")
    first.db.close()

    second = SqliteMemoryStore(Database(url))
    facts = second.recall("org_1", "u_a")
    assert [fact.value for fact in facts] == ["v1"]
    assert facts[0].tags == ("persist",)
    assert [item["summary"] for item in second.recall_episodes("org_1", "u_a")] == ["摘要"]
    second.db.close()
