"""发布策略离线回归：隔离路由函数，不连接数据库或引擎。"""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException


def update_route():
    source = Path(__file__).parents[1] / "app" / "main.py"
    tree = ast.parse(source.read_text(encoding="utf-8-sig"))
    route = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                 and node.name == "update_publish")
    route.decorator_list = []
    route.returns = None
    for arg in route.args.args:
        arg.annotation = None
    session = MagicMock()
    context = MagicMock()
    context.__enter__.return_value = session
    namespace = {
        "get_session": lambda: context, "PublishTask": object,
        "HTTPException": HTTPException,
        "AI_DECLARATIONS": ("none", "ai_generated", "ai_best_effort"),
        "_publish_dict": lambda task: vars(task).copy(),
    }
    exec(compile(ast.Module(body=[route], type_ignores=[]), str(source), "exec"), namespace)
    return namespace["update_publish"], session


def body(**changes):
    values = dict(account_id=None, title=None, desc=None, topics=None,
                  location=None, visibility=None, allow_save=None, ai_declaration=None,
                  allow_comment=None, allow_duet=None, allow_stitch=None)
    values.update(changes)
    return SimpleNamespace(**values, model_fields_set=set(changes))


@pytest.mark.parametrize("status", ["failed", "draft", "canceled", "pending"])
@pytest.mark.parametrize("content_edit", [False, True])
def test_declaration_only_keeps_failed_until_explicit_trigger(status, content_edit):
    route, session = update_route()
    task = SimpleNamespace(status=status, platform="douyin", scheduled_at=None,
                           scheduled_at_is_utc=True, ai_declaration="ai_generated",
                           error="之前失败的诊断")
    session.get.return_value = task
    changes = {"ai_declaration": "ai_best_effort"}
    if content_edit:
        changes["desc"] = "修订正文"
    result = asyncio.run(route(7, body(**changes)))
    assert result["ai_declaration"] == "ai_best_effort"
    if status == "failed" and not content_edit:
        assert result["status"] == "failed"
        assert result["error"] == "之前失败的诊断"
    else:
        assert result["status"] == "pending"
        if status != "pending":
            assert result["error"] == ""
    session.commit.assert_called_once()


def test_kuaishou_best_effort_is_rejected_without_task_mutation():
    route, session = update_route()
    task = SimpleNamespace(status="failed", platform="kuaishou", scheduled_at=None,
                           scheduled_at_is_utc=True, ai_declaration="ai_generated")
    session.get.return_value = task
    with pytest.raises(HTTPException) as caught:
        asyncio.run(route(7, body(ai_declaration="ai_best_effort")))
    assert caught.value.status_code == 400
    assert task.ai_declaration == "ai_generated" and task.status == "failed"
    session.commit.assert_not_called()
