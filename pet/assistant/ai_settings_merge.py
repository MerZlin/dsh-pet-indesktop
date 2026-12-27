# -*- coding: utf-8 -*-
"""模型设置重读时的三方合并（纯函数，不碰 Qt）。

重读期间用户可能继续改文档；回执落地时不能拿盘上那份直接覆盖本地编辑，
也不能把本地编辑无声丢掉。这里把「旧基线 → 本地草稿」的差异叠加到刚读到的
文档上：连接按 connectionId、模型按 id 对齐，只覆盖本地真的改动过的字段。
首读期间的本地增删连接/表单/凭据引用由 `merge_initial_local_document` 按同一套
(connectionId, modelId) 坐标合并，控制器在窗口销毁后接管待写内容时复用同一函数。
"""
from __future__ import annotations

import copy
from typing import Any, Mapping

AUTH_MODE_NONE = "none"


def _merge_models(base_models, local_models, loaded_models):
    target = [copy.deepcopy(row) for row in loaded_models or []]
    base_by_id = {str(row.get("id") or ""): row for row in base_models or []
                  if isinstance(row, Mapping)}
    local_by_id = {str(row.get("id") or ""): row for row in local_models or []
                   if isinstance(row, Mapping)}
    deleted = set(base_by_id) - set(local_by_id)
    if deleted:
        target = [row for row in target if str(row.get("id") or "") not in deleted]
    by_id = {str(row.get("id") or ""): row for row in target if isinstance(row, Mapping)}
    for model_id, local_row in local_by_id.items():
        if not model_id:
            continue
        base_row = base_by_id.get(model_id)
        if model_id not in by_id:
            target.append(copy.deepcopy(dict(local_row)))
            continue
        if local_row == base_row:
            continue
        current = by_id[model_id]
        for key in set(local_row) | set(base_row or {}):
            if key == "facts" and isinstance(local_row.get("facts"), Mapping) \
                    and isinstance((base_row or {}).get("facts"), Mapping):
                facts = dict(current.get("facts") or {})
                base_facts = (base_row or {}).get("facts") or {}
                local_facts = local_row.get("facts") or {}
                for fact_key in set(local_facts) | set(base_facts):
                    if local_facts.get(fact_key) != base_facts.get(fact_key):
                        if fact_key in local_facts:
                            facts[fact_key] = copy.deepcopy(local_facts[fact_key])
                        else:
                            facts.pop(fact_key, None)
                current["facts"] = facts
                continue
            if (base_row or {}).get(key) != local_row.get(key):
                if key in local_row:
                    current[key] = copy.deepcopy(local_row[key])
                else:
                    current.pop(key, None)
    return target


def _merge_connection(base_conn, local_conn, loaded_conn):
    target = copy.deepcopy(loaded_conn)
    for key in set(local_conn) | set(base_conn or {}):
        if key == "models":
            continue
        if (base_conn or {}).get(key) != local_conn.get(key):
            if key == "label":
                text = str(local_conn.get("label") or "").strip()
                if text:
                    target["label"] = text
                else:
                    target.pop("label", None)
            elif key in local_conn:
                target[key] = copy.deepcopy(local_conn[key])
            else:
                target.pop(key, None)
    local_models = local_conn.get("models") or []
    base_models = (base_conn or {}).get("models") or []
    if local_models != base_models:
        target["models"] = _merge_models(base_models, local_models,
                                         target.get("models") or [])
    return target


def merge_reloaded_document(base: Mapping[str, Any] | None, local: Mapping[str, Any] | None,
                            loaded: Mapping[str, Any] | None) -> dict[str, Any]:
    """把本地相对旧基线的改动叠加到刚读到的文档上。"""
    base = copy.deepcopy(dict(base or {}))
    local = copy.deepcopy(dict(local or {}))
    merged = copy.deepcopy(dict(loaded or {}))
    for key in set(local) | set(base):
        if key in ("connections", "assistantModelRef"):
            continue
        if local.get(key) != base.get(key):
            if key in local:
                merged[key] = copy.deepcopy(local[key])
            else:
                merged.pop(key, None)
    base_conns = {str(row.get("connectionId") or ""): row
                  for row in base.get("connections") or [] if isinstance(row, Mapping)}
    local_conns = {str(row.get("connectionId") or ""): row
                   for row in local.get("connections") or [] if isinstance(row, Mapping)}
    connections = [copy.deepcopy(dict(row)) for row in merged.get("connections") or []]
    positions = {str(row.get("connectionId") or ""): index
                 for index, row in enumerate(connections)}
    for connection_id, local_conn in local_conns.items():
        base_conn = base_conns.get(connection_id)
        if local_conn == base_conn:
            continue
        if connection_id in positions:
            index = positions[connection_id]
            connections[index] = _merge_connection(base_conn, local_conn, connections[index])
        else:
            connections.append(copy.deepcopy(dict(local_conn)))
            positions[connection_id] = len(connections) - 1
    merged["connections"] = connections
    base_ref = base.get("assistantModelRef") or {}
    local_ref = local.get("assistantModelRef") or {}
    if local_ref != base_ref:
        if local_ref:
            merged["assistantModelRef"] = copy.deepcopy(local_ref)
        else:
            merged.pop("assistantModelRef", None)
    return merged


def _connection_id(row: Mapping[str, Any]) -> str:
    return str(row.get("connectionId") or "")


def _find_row(connections: list[dict[str, Any]], connection_id: str):
    return next((row for row in connections
                 if _connection_id(row) == str(connection_id or "")), None)


def _merge_missing_models(target_row: dict[str, Any], source_row: Mapping[str, Any]) -> None:
    models = [dict(item) for item in target_row.get("models") or []]
    known = {str(item.get("id") or "") for item in models}
    for item in source_row.get("models") or []:
        model_id = str(item.get("id") or "")
        if model_id and model_id not in known:
            models.append(copy.deepcopy(dict(item)))
            known.add(model_id)
    target_row["models"] = models


def _apply_form_delta(row: dict[str, Any], state: Mapping[str, Any]) -> None:
    now = state.get("form") or {}
    before = state.get("base_form") or {}
    base_url = str(now.get("base_url") or "").strip()
    if now.get("base_url") != before.get("base_url") and base_url:
        row["baseUrl"] = base_url
    if now.get("protocol") != before.get("protocol") or now.get("provider") != before.get("provider"):
        protocol = str(state.get("selected_protocol") or "")
        if protocol:
            row["protocol"] = protocol
    if now.get("auth") != before.get("auth"):
        if state.get("selected_auth_mode") == AUTH_MODE_NONE:
            row["authMode"] = AUTH_MODE_NONE
        else:
            row.pop("authMode", None)
    if now.get("label") != before.get("label"):
        label_text = str(now.get("label") or "").strip()
        if label_text:
            row["label"] = label_text
        else:
            row.pop("label", None)
    credential_ref = str(state.get("credential_ref") or "")
    if credential_ref and credential_ref != state.get("base_credential_ref"):
        row["credentialRef"] = credential_ref


def _reference_valid(document: Mapping[str, Any], reference: Mapping[str, Any]) -> bool:
    connection_id = str(reference.get("connectionId") or "")
    model_id = str(reference.get("modelId") or "")
    if not connection_id or not model_id:
        return False
    row = _find_row(list(document.get("connections") or []), connection_id)
    if row is None:
        return False
    return any(str(entry.get("id") or "") == model_id for entry in row.get("models") or [])


def compose_reference(document: Mapping[str, Any], connection_id: str, protocol: str) -> dict[str, Any]:
    """与设置窗「保存时默认模型引用」同一口径：不替用户把默认换到别的连接。"""
    reference = dict(document.get("assistantModelRef") or {})
    target = str(connection_id or "")
    row = _find_row(list(document.get("connections") or []), target)
    models = [str(entry.get("id") or "") for entry in (row or {}).get("models") or []]
    if str(reference.get("connectionId") or "") == target:
        model_id = str(reference.get("modelId") or "")
        if model_id not in models:
            model_id = models[0] if models else ""
        if not model_id:
            return reference
        return {"connectionId": target, "modelId": model_id,
                "protocol": str(protocol or "")}
    if _reference_valid(document, reference):
        return reference
    if models:
        return {"connectionId": target, "modelId": models[0],
                "protocol": str(protocol or "")}
    return reference


def _default_connection_id(connections: list[dict[str, Any]], reference: Mapping[str, Any]) -> str:
    target = str(reference.get("connectionId") or "")
    if target and _find_row(connections, target) is not None:
        return target
    return _connection_id(connections[0]) if connections else ""


def merge_initial_local_document(loaded_doc: Mapping[str, Any],
                                 state: Mapping[str, Any]) -> dict[str, Any]:
    """首读未回来时的本地改动合并到刚读到的文档上。

    显式新增的连接（`added_connections` + 草稿里的 connectionId）按 ID 保留为独立连接；
    只改占位表单时的占位行只贡献模型，不顶替读回默认连接的身份/字段。
    """
    merged = copy.deepcopy(dict(loaded_doc or {}))
    connections = [dict(row) for row in (merged.get("connections") or [])]
    by_id = {_connection_id(row): row for row in connections}
    reference = dict(merged.get("assistantModelRef") or {})
    default_id = _default_connection_id(connections, reference)
    local_doc = state.get("local_document") or {}
    local_connections = [dict(row) for row in (local_doc.get("connections") or [])]
    added_ids = {str(item or "") for item in state.get("added_connections") or []}
    for local_row in local_connections:
        connection_id = _connection_id(local_row)
        if connection_id in added_ids and connection_id not in by_id:
            row = copy.deepcopy(local_row)
            connections.append(row)
            by_id[connection_id] = row
    for local_row in local_connections:
        connection_id = _connection_id(local_row)
        if connection_id in added_ids:
            continue
        target = by_id.get(connection_id) if connection_id else None
        if target is None:
            target = by_id.get(default_id)
        if target is None:
            target = {
                "connectionId": connection_id or default_id or str(state.get("connection_id") or "conn:default"),
                "protocol": str(state.get("selected_protocol") or "openai_chat"),
                "baseUrl": "",
                "models": [],
            }
            connections.append(target)
            by_id[_connection_id(target)] = target
            if not default_id:
                default_id = _connection_id(target)
        _merge_missing_models(target, local_row)
    target_id = str(state.get("connection_id") or "")
    if target_id not in by_id:
        target_id = default_id
    target = by_id.get(target_id)
    if target is None:
        target_id = target_id or str(reference.get("connectionId") or "conn:default")
        target = {"connectionId": target_id, "protocol": "openai_chat",
                  "baseUrl": "", "models": []}
        connections.append(target)
        by_id[target_id] = target
    _apply_form_delta(target, state)
    merged["connections"] = connections
    merged["assistantModelRef"] = compose_reference(
        merged, target_id, str(state.get("selected_protocol") or ""))
    return merged


def merge_loaded_local_document(loaded_doc: Mapping[str, Any],
                                state: Mapping[str, Any]) -> dict[str, Any]:
    """页面已加载过的重读：按旧基线三方合并，再套用同一份默认引用规则。"""
    merged = merge_reloaded_document(
        state.get("base_document") or {}, state.get("local_document") or {}, loaded_doc)
    connections = list(merged.get("connections") or [])
    by_id = {_connection_id(row): row for row in connections}
    reference = dict(merged.get("assistantModelRef") or {})
    target_id = str(state.get("connection_id") or "")
    if target_id not in by_id:
        target_id = _default_connection_id(connections, reference)
    merged["assistantModelRef"] = compose_reference(
        merged, target_id, str(state.get("selected_protocol") or ""))
    return merged


def merge_pending_local_document(loaded_doc: Mapping[str, Any],
                                 state: Mapping[str, Any]) -> dict[str, Any]:
    """窗口已关闭后控制器重放加载期提交：按当时是否已加载过选对应合并。"""
    if state.get("loaded"):
        return merge_loaded_local_document(loaded_doc, state)
    return merge_initial_local_document(loaded_doc, state)
