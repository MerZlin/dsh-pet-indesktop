# -*- coding: utf-8 -*-
"""受控执行 v2：产品侧 `RequestPort`（SPEC §2.1 / §2.2 / §2.3.5 闸门第 5–7 步）。

协调器只认三个调用（`evaluate` → `build` → `verify`），分工固定：

- `evaluate(submission)`：闸门第 5 步。schema + 路径契约 + 配方 + 分级，产出**无副作用**
  的候选（含候选指纹——它在建替身之前就能算出来，所以第 6 步的账本查得成）。
  它**只读**文件系统（算 `content_digest` / `dir_identity`），不建目录、不写文件。
- `build(candidate, request_id)`：T2。建替身目录、构造真实环境与真实 cwd、算
  `content_digests` / `dir_identity` / `workspace_fingerprint` / `exe` 身份、算
  `request_digest`，返回深不可变的 :class:`ExecutionRequest`。**它有副作用**（建替身），
  半途失败时替身由协调器按 `request_id` 处置（事务契约写在 `RequestPort` 的 docstring）。
- `verify(request)`：T9 与提交临界区 9b 的重算。返回 `None` 或**只可能**是这五个码：
  `request_stale` / `stale_at_commit` / `identity_changed` / `cwd_missing` /
  `session_closed` / `policy_changed`——别的码在 9b 没有对应的终态行（§2.7.4），写出去
  就是 `AuditSchemaError`。因此**exe 身份变化在这里落 `identity_changed`**，不是
  `exe_changed`（后者只属于闸门第 5 步的 `denied/recipe_unavailable` 族）。

写入历史（§1.3/§1.4 的升档）由装配层注入的 `history_provider` 给出。**没有 L1 写工具
时**（`chat_agent_write_enabled` 关掉之后）本进程不存在应用侧写入口，历史因此是
**完整**的空历史：L2 版本查询保持 L2。一旦写工具挂上而它还没经过 `WorkspaceGate`
（阶段四遗留），这里会如实交回 `complete=False`——按 §1.3「未知历史一律按不可信处理」
升档并提示，而不是声称「本回合并没写过」。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Iterable

from . import env as env_module
from . import exe as exe_module
from . import identity as identity_module
from .policy import (
    CapabilityTier,
    TierReason,
    WriteHistory,
    dedupe_fingerprint,
    decide_effective_tier,
    env_fingerprint,
    env_semantic_fingerprint,
)
from .recipes import POLICY_VERSION, RECIPES_BY_ID
from .request import ExecutionRequest
from .schema import (
    CWD_ROLE_SANDBOX,
    CWD_ROLES,
    OutputBudget,
    PathContext,
    Recipe,
    RequestRejected,
    ValidatedParam,
    build_argv_for,
    checked_recipe,
    resolve_params,
    validate_params,
)

__all__ = ["ExecCandidate", "RecipeRequestPort", "turn_write_history"]

#: 候选指纹用的替身根占位 id（只用来算 `<sandbox:...>` 占位符，不落盘、不进请求）。
_CANDIDATE_ID = "candidate"


def turn_write_history(
    *,
    session_id: str,
    turn_uid: str,
    generation_at_turn_start: int,
    generation_now: int,
    touched: Iterable[tuple[str, int]] = (),
    complete: bool = True,
) -> WriteHistory:
    """把 `WorkspaceGate` 的观测拼成 `WriteHistory`（§1.3/§1.4 的升档输入）。"""
    from .policy import WriteHistoryEntry

    entries = tuple(
        WriteHistoryEntry(real_path=path, workspace_gen=int(gen), session_id=session_id, turn_uid=turn_uid)
        for path, gen in touched
    )
    return WriteHistory(
        session_id=session_id,
        turn_uid=turn_uid,
        workspace_gen_at_turn_start=int(generation_at_turn_start),
        workspace_gen_now=int(generation_now),
        entries=entries,
        complete=bool(complete),
    )


@dataclass(frozen=True, slots=True)
class ExecCandidate:
    """闸门第 5 步的产物：一次请求的全部**无副作用**判定结果。

    `session_id` / `turn_uid` / `character` 也在里面：它们来自 `Submission`，而
    `RequestPort.build(candidate, request_id)` 的签名不带这三项——把它们留在候选里
    是让 `request_digest` 仍然覆盖 §1.4 的字段全集（这三项按 §1.4 属于授权摘要）。
    """

    recipe: Recipe
    params: tuple[tuple[str, object], ...]
    resolved: tuple[ValidatedParam, ...]
    effective_tier: CapabilityTier
    tier_reasons: tuple[TierReason, ...]
    exe_path: str
    exe_digest: str
    final_argv: tuple[str, ...]
    cwd_role: str
    content_digests: tuple[tuple[str, str], ...]
    dir_identity: str | None
    fingerprint: str
    timeout_s: int
    output_budget: OutputBudget
    session_id: str = ""
    turn_uid: str = ""
    character: str = ""

    @property
    def recipe_id(self) -> str:
        return self.recipe.recipe_id

    @property
    def relpath_targets(self) -> tuple[str, ...]:
        return tuple(item.real_path for item in self.resolved if item.real_path)


class RecipeRequestPort:
    """配方 → 请求的产品实现（`RequestPort` 协议的三段）。"""

    def __init__(
        self,
        *,
        config_dir: str,
        workspace_root: str,
        registry: exe_module.ExeRegistry,
        protected_roots: Iterable[str] = (),
        system_root: str | None = None,
        history_provider: Callable[[], WriteHistory | None] | None = None,
        session_valid: Callable[[], bool] | None = None,
        generation_provider: Callable[[], int] | None = None,
        recipes=RECIPES_BY_ID,
    ) -> None:
        self.config_dir = str(config_dir)
        self.workspace_root = os.path.realpath(str(workspace_root))
        self.registry = registry
        self.protected_roots = tuple(str(root) for root in protected_roots)
        self.system_root = system_root or os.environ.get("SystemRoot") or r"C:\Windows"
        self._history_provider = history_provider
        self._session_valid = session_valid
        self._generation_provider = generation_provider
        self.recipes = recipes

    # ---- 共用小工具 -------------------------------------------------------

    def _path_context(self) -> PathContext:
        return PathContext(workspace_root=self.workspace_root, protected_roots=self.protected_roots)

    def _sandbox(self, request_id: str) -> env_module.SandboxLayout:
        return env_module.sandbox_layout(self.config_dir, request_id)

    def _environment(self, layout: env_module.SandboxLayout):
        return env_module.build_environment(
            layout,
            system_root=self.system_root,
            trusted_exe_dirs=self.registry.trusted_dirs(),
        )

    def _cwd_for(self, cwd_role: str, layout: env_module.SandboxLayout) -> str:
        if cwd_role not in CWD_ROLES:
            raise RequestRejected("schema_invalid", f"未知 cwd_role {cwd_role!r}")
        return layout.cwd if cwd_role == CWD_ROLE_SANDBOX else self.workspace_root

    def _content_digests(self, resolved: Iterable[ValidatedParam]) -> tuple[tuple[str, str], ...]:
        pairs: list[tuple[str, str]] = []
        for item in resolved:
            if item.real_path is None or not os.path.isfile(item.real_path):
                continue
            pairs.append((str(item.value), identity_module.content_digest(item.real_path)))
        return tuple(pairs)

    def _dir_identity(self, resolved: Iterable[ValidatedParam]) -> str | None:
        for item in resolved:
            if item.real_path is not None and os.path.isdir(item.real_path):
                return identity_module.dir_identity(self.workspace_root, item.real_path).digest
        return None

    def set_history_provider(self, provider: Callable[[], WriteHistory | None] | None) -> None:
        """装配层注入升档历史（构造期拿不到协调器/`WorkspaceGate`，只能事后接）。"""
        self._history_provider = provider

    def _write_history(self) -> WriteHistory | None:
        if self._history_provider is None:
            return None
        return self._history_provider()

    def _generation(self) -> int:
        """T2 那一刻的工作区代次（`WorkspaceGate.generation` 的注入式读取）。

        没注入时取 0：那意味着装配层没有把 gate 接进来，此时提交临界区的代次比对
        只能靠 0 == 0 —— 由装配层的测试守住（`test_agent_exec_port.py` 断言注入生效）。
        """
        if self._generation_provider is None:
            return 0
        return int(self._generation_provider())

    # ---- 闸门第 5 步 ------------------------------------------------------

    def evaluate(self, submission) -> "Candidate":  # noqa: F821 - protocol 类型在 coordinator
        from .coordinator import Candidate

        payload = submission.payload
        if not isinstance(payload, dict):
            raise RequestRejected("schema_invalid", "请求必须是 {recipe_id, params} 对象")
        extra = set(payload) - {"recipe_id", "params"}
        if extra:
            raise RequestRejected("schema_invalid", f"未知字段 {sorted(extra)}（不接受额外参数）")
        recipe = checked_recipe(payload.get("recipe_id"), self.recipes)
        values = validate_params(recipe, payload.get("params") or {})
        resolved = resolve_params(recipe, values, self._path_context())

        decision = decide_effective_tier(
            min_tier=recipe.min_tier,
            implicit_capabilities=recipe.implicit_capabilities,
            relpath_targets=[item.real_path for item in resolved if item.real_path],
            write_history=self._write_history(),
        )
        try:
            resolved_exe = self.registry.require(recipe.exe_ref)
        except exe_module.ExeError as exc:
            raise RequestRejected(exc.code, exc.detail) from exc

        final_argv = build_argv_for(recipe, exe_path=resolved_exe.path, resolved=resolved)
        content_digests = self._content_digests(resolved)
        dir_digest = self._dir_identity(resolved)

        layout = self._sandbox(_CANDIDATE_ID)
        env_map = self._environment(layout)
        # 分模块配方的单次上限按模块取（`py_module` 的 ruff 不需要 pytest 的 600 秒）。
        timeout_s = recipe.timeout_for(values)
        fingerprint = dedupe_fingerprint(
            recipe_id=recipe.recipe_id,
            recipe_version=recipe.recipe_version,
            effective_tier=decision.tier,
            final_argv=final_argv,
            cwd_role=recipe.cwd_role,
            workspace_real_root=self.workspace_root,
            timeout_s=timeout_s,
            output_budget=recipe.output_budget.as_tuple(),
            env_map=env_map,
            sandbox_root=layout.root,
            content_digests=content_digests,
            dir_identity=dir_digest,
        )
        candidate = ExecCandidate(
            recipe=recipe,
            params=values,
            resolved=resolved,
            effective_tier=decision.tier,
            tier_reasons=decision.reasons,
            exe_path=resolved_exe.path,
            exe_digest=resolved_exe.digest,
            final_argv=final_argv,
            cwd_role=recipe.cwd_role,
            content_digests=content_digests,
            dir_identity=dir_digest,
            fingerprint=fingerprint,
            timeout_s=timeout_s,
            output_budget=recipe.output_budget,
            session_id=str(getattr(submission, "session_id", "") or ""),
            turn_uid=str(getattr(submission, "turn_uid", "") or ""),
            character=str(getattr(submission, "character", "") or ""),
        )
        return Candidate(fingerprint=fingerprint, payload=candidate)

    # ---- T2 构造请求 ------------------------------------------------------

    def build(self, candidate, request_id: str) -> ExecutionRequest:
        payload = candidate.payload
        if not isinstance(payload, ExecCandidate):
            raise RequestRejected("schema_invalid", "候选缺少配方判定结果")

        layout = self._sandbox(request_id)
        # 替身建不出来不是「请求非法」：让 `SandboxError` 原样上抛，协调器按
        # 「未进原子段的未预期异常」落 `denied/internal_error`，并按 request_id 处置
        # 半途建出的目录（`RequestPort.build` 的事务契约）。硬塞成 `schema_invalid`
        # 会让用户看到「参数不合法」，而真正的原因是磁盘/权限。
        env_module.create_sandbox(layout)
        env_map = self._environment(layout)

        try:
            resolved_exe = self.registry.require(payload.recipe.exe_ref)
        except exe_module.ExeError as exc:
            raise RequestRejected(exc.code, exc.detail) from exc

        content_digests = self._content_digests(payload.resolved)
        dir_digest = self._dir_identity(payload.resolved)
        cwd = self._cwd_for(payload.cwd_role, layout)
        fingerprint = dedupe_fingerprint(
            recipe_id=payload.recipe.recipe_id,
            recipe_version=payload.recipe.recipe_version,
            effective_tier=payload.effective_tier,
            final_argv=payload.final_argv,
            cwd_role=payload.cwd_role,
            workspace_real_root=self.workspace_root,
            timeout_s=payload.timeout_s,
            output_budget=payload.output_budget.as_tuple(),
            env_map=env_map,
            sandbox_root=layout.root,
            content_digests=content_digests,
            dir_identity=dir_digest,
        )
        return ExecutionRequest(
            request_id=request_id,
            session_id=payload.session_id,
            turn_uid=payload.turn_uid,
            character=payload.character,
            recipe_id=payload.recipe.recipe_id,
            recipe_version=payload.recipe.recipe_version,
            policy_version=POLICY_VERSION,
            effective_tier=payload.effective_tier,
            tier_reasons=payload.tier_reasons,
            params=payload.params,
            final_argv=payload.final_argv,
            cwd=cwd,
            cwd_role=payload.cwd_role,
            exe_identity=tuple(resolved_exe.as_pairs()),
            workspace_fingerprint=identity_module.workspace_fingerprint(self.workspace_root),
            workspace_gen=self._generation(),
            env_map=env_map,
            env_fingerprint=env_fingerprint(env_map),
            env_semantic_fingerprint=env_semantic_fingerprint(env_map, layout.root),
            content_digests=content_digests,
            dir_identity=dir_digest,
            timeout_s=int(payload.timeout_s),
            fingerprint=fingerprint,
            output_budget=payload.output_budget,
        )

    # ---- T9 / 9b 的重算 ----------------------------------------------------

    def verify(self, request) -> str | None:
        if POLICY_VERSION != request.policy_version:
            return "policy_changed"
        if self._session_valid is not None and not self._session_valid():
            return "session_closed"

        if request.cwd_role == CWD_ROLE_SANDBOX:
            if not os.path.isdir(request.cwd) or os.listdir(request.cwd):
                return "cwd_missing"
        elif not os.path.isdir(request.cwd):
            return "cwd_missing"

        try:
            if identity_module.workspace_fingerprint(self.workspace_root) != request.workspace_fingerprint:
                return "identity_changed"
        except identity_module.IdentityError:
            return "identity_changed"

        for relpath, digest in request.content_digests:
            segments = [segment for segment in relpath.replace("\\", "/").split("/") if segment not in ("", ".")]
            real = os.path.realpath(os.path.join(self.workspace_root, *segments))
            try:
                if identity_module.content_digest(real) != digest:
                    return "identity_changed"
            except OSError:
                return "identity_changed"

        if request.dir_identity is not None:
            targets = self._dir_targets(request)
            if not targets:
                # 目录操作数已经不在（被删/被改名）：拿不到任何条目，等同身份变化。
                return "identity_changed"
            for item in targets:
                current = identity_module.dir_identity(self.workspace_root, item)
                if current.digest != request.dir_identity:
                    return "identity_changed"

        try:
            resolved_exe = self.registry.require(self._exe_ref_for(request))
        except exe_module.ExeError:
            return "identity_changed"
        if dict(resolved_exe.as_pairs()) != {key: value for key, value in request.exe_identity}:
            return "identity_changed"
        return None

    # ---- 重算需要的最小上下文 ---------------------------------------------

    def _dir_targets(self, request) -> tuple[str, ...]:
        """目录操作数的真实路径（由配方声明 + 参数快照还原；只取 kind=dir 的那一项）。"""
        recipe = self.recipes.get(request.recipe_id)
        if recipe is None:
            return ()
        targets: list[str] = []
        params = dict(request.params)
        for spec in recipe.params:
            if spec.kind != "relpath" or spec.path_kind != "file_or_dir":
                continue
            value = params.get(spec.name)
            if not isinstance(value, str):
                continue
            candidate = os.path.realpath(os.path.join(self.workspace_root, *value.replace("\\", "/").split("/")))
            if os.path.isdir(candidate):
                targets.append(candidate)
        return tuple(targets)

    def _exe_ref_for(self, request) -> str:
        recipe = self.recipes.get(request.recipe_id)
        if recipe is None:
            raise exe_module.ExeError("recipe_not_found", f"未知配方 {request.recipe_id!r}")
        return recipe.exe_ref
