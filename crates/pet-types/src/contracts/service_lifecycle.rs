//! `service-lifecycle.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/service-lifecycle.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/service-lifecycle.schema.json",
        "G1-5 Service Lifecycle and Owner Arbitration",
        object([
                    ("documentId", def_ref("namespacedId")),
                    ("profileId", def_ref("profileId")),
                    ("serviceInstances", array_of(
                        def_ref("serviceInstance"),
                    )),
                    ("clients", array_of(
                        def_ref("clientRecord"),
                    )),
                    ("leases", array_of(
                        def_ref("leaseRecord"),
                    )),
                    ("supervisions", array_of(
                        def_ref("supervisionRecord"),
                    )),
                    ("userActions", array_of(
                        def_ref("userActionRecord"),
                    )),
                    ("phaseEvents", array_of(
                        def_ref("phaseEvent"),
                    )),
                ])
                .required(["documentId", "profileId", "serviceInstances", "clients", "leases", "supervisions", "userActions", "phaseEvents"])
                .closed()
                .describe("每数据根唯一服务/写者、启动仲裁、实例 epoch、attach/detach/stop/settled/close 相位、桌面绑定与后台模式、远程 lease、Windows Job Object 归属与归属判定。结构默认拒绝：写不出非法结构（例如 ownerKind 不是 service 自身、Job handle 可继承、终止依据引用命令行）。跨记录规则见 service-lifecycle.md §12（规则号 L1–L15），由 fixture 的 rejectLevel=rule 负例覆盖。")
        ,
        vec![
            ("namespacedId", string()
            .min_len(3)
            .max_len(256)
            .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")),
            ("profileId", def_ref("namespacedId")),
            ("timestamp", string()
            .pattern("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")),
            ("sha256", string()
            .pattern("^sha256:[0-9a-f]{64}$")),
            ("profileMode", enum_strs(&["desktop_bound", "background_task", "isolated_run"])
            .typed(TypeName::String)
            .describe("desktop_bound = 桌面绑定（默认）；background_task = 用户显式启用的后台任务；isolated_run = 独立数据根的一次性离线执行。")),
            ("servicePhase", enum_strs(&["starting", "active", "draining", "settled", "closed"])
            .typed(TypeName::String)
            .describe("服务相位。唯一合法的推进是 none→starting→active→draining→settled→closed；启动失败与强杀都不允许直连 closed，必须先写出一条到 settled 的静止断言（starting→settled 只能由 start_failed 触发，active/draining→settled 只能由 force_killed 触发）。draining 期间拒绝新任务。")),
            ("lifetimeBoundTo", enum_strs(&["product_exit", "service", "user_logoff", "invocation"])
            .typed(TypeName::String)
            .describe("服务生命周期的依据。没有 client 这个取值：短命 UI/CLI 永远不是服务 owner。")),
            ("enabledBy", enum_strs(&["product_default", "user_explicit"])
            .typed(TypeName::String)),
            ("resourceBudget", object([
                ("maxRssMiB", integer()
                .min(64)),
                ("maxChildProcesses", integer()
                .min(0)),
                ("maxConcurrentSessions", integer()
                .min(1)),
                ("maxIdleShutdownMs", integer()
                .min(0)),
            ])
            .required(["maxRssMiB", "maxChildProcesses", "maxConcurrentSessions", "maxIdleShutdownMs"])
            .closed()
            .describe("两种模式都必须可见、可关闭、有资源预算；预算不是可选装饰。")),
            ("endpointRef", object([
                ("kind", enum_strs(&["named_pipe", "unix_socket"])
                .typed(TypeName::String)),
                ("nameContainsProfileId", const_bool(true)),
            ])
            .required(["kind", "nameContainsProfileId"])
            .closed()
            .describe("锁名/pipe 名/日志路径都必须含 profileId，而不仅是 user SID。")),
            ("quiescence", object([
                ("executionQuiescent", const_bool(true)),
                ("unknownSideEffects", integer()
                .min(0)),
                ("unreconciledOperationIds", array_of(
                    def_ref("namespacedId"),
                )),
                ("acceptNewWork", const_bool(false)),
                ("lastEventSequence", integer()
                .min(0)),
            ])
            .required(["executionQuiescent", "unknownSideEffects", "unreconciledOperationIds", "acceptNewWork"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("unknownSideEffects", Node::default()
                        .min(1)),
                    ])
                    .required(["unknownSideEffects"]),
                    properties_only([
                        ("unreconciledOperationIds", Node::default()
                        .min_items(1)),
                    ]),
                ),
                when(
                    properties_only([
                        ("unknownSideEffects", const_int(0)),
                    ])
                    .required(["unknownSideEffects"]),
                    properties_only([
                        ("unreconciledOperationIds", Node::default()
                        .max_items(0)),
                    ]),
                ),
            ])
            .describe("settled 的证据块：执行真实静止、不再接新活；未知副作用如实计数并逐条列出，不强制清零（unknown 是事实，不是待抹掉的污点）。")),
            ("serviceInstance", object([
                ("instanceId", def_ref("namespacedId")),
                ("profileId", def_ref("profileId")),
                ("instanceEpoch", integer()
                .min(1)),
                ("mode", def_ref("profileMode")),
                ("ownerKind", const_str("service_self")
                .describe("服务 owner 只能是服务自身。短命 UI/CLI client 只能 attach，不能成为 owner。")),
                ("lifetimeBoundTo", def_ref("lifetimeBoundTo")),
                ("enabledBy", def_ref("enabledBy")),
                ("supersedesEpoch", integer()
                .nullable()
                .min(1)),
                ("dataRoot", object([
                    ("isolated", boolean()),
                    ("storeFormatVersion", string()
                    .min_len(1)),
                ])
                .required(["isolated"])
                .closed()),
                ("endpoint", def_ref("endpointRef")),
                ("phase", def_ref("servicePhase")),
                ("acceptingSubmissions", boolean()),
                ("startedAt", def_ref("timestamp")),
                ("settledAt", any_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("closedAt", any_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("resourceBudget", def_ref("resourceBudget")),
                ("visible", const_bool(true)),
                ("userStoppable", const_bool(true)),
                ("quiescence", any_of(vec![
                    def_ref("quiescence"),
                    null_type(),
                ])),
                ("backgroundTasks", array_of(
                    object([
                        ("taskId", def_ref("namespacedId")),
                        ("ownerInstanceId", def_ref("namespacedId")),
                        ("ownerInstanceEpoch", integer()
                        .min(1)),
                        ("survivesUiExit", const_bool(true)),
                        ("nextDueAt", def_ref("timestamp")),
                    ])
                    .required(["taskId", "ownerInstanceId", "ownerInstanceEpoch", "survivesUiExit"])
                    .closed(),
                )
                .describe("后台任务（预约提醒/定时任务）必须挂在某个活着的 owner 上，不能只是 UI 里的一个想法。")),
            ])
            .required(["instanceId", "profileId", "instanceEpoch", "mode", "ownerKind", "lifetimeBoundTo", "enabledBy", "dataRoot", "endpoint", "phase", "acceptingSubmissions", "startedAt", "settledAt", "closedAt", "resourceBudget", "visible", "userStoppable", "quiescence"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("phase", const_str("active")),
                    ])
                    .required(["phase"]),
                    properties_only([
                        ("acceptingSubmissions", const_bool(true)),
                        ("settledAt", null_type()),
                        ("closedAt", null_type()),
                        ("quiescence", null_type()),
                    ]),
                ),
                when(
                    properties_only([
                        ("phase", enum_strs(&["draining", "settled", "closed"])),
                    ])
                    .required(["phase"]),
                    properties_only([
                        ("acceptingSubmissions", const_bool(false)),
                    ]),
                ),
                when(
                    properties_only([
                        ("phase", const_str("settled")),
                    ])
                    .required(["phase"]),
                    properties_only([
                        ("settledAt", def_ref("timestamp")),
                        ("closedAt", null_type()),
                        ("quiescence", def_ref("quiescence")),
                    ])
                    .required(["settledAt", "quiescence"]),
                ),
                when(
                    properties_only([
                        ("phase", const_str("closed")),
                    ])
                    .required(["phase"]),
                    properties_only([
                        ("settledAt", def_ref("timestamp")),
                        ("closedAt", def_ref("timestamp")),
                        ("quiescence", def_ref("quiescence")),
                    ])
                    .required(["settledAt", "closedAt", "quiescence"]),
                ),
                when(
                    properties_only([
                        ("mode", const_str("desktop_bound")),
                    ])
                    .required(["mode"]),
                    properties_only([
                        ("lifetimeBoundTo", enum_strs(&["product_exit", "user_logoff"])),
                        ("enabledBy", const_str("product_default")),
                        ("dataRoot", properties_only([
                            ("isolated", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("mode", const_str("background_task")),
                    ])
                    .required(["mode"]),
                    properties_only([
                        ("lifetimeBoundTo", const_str("service")),
                        ("enabledBy", const_str("user_explicit")),
                        ("dataRoot", properties_only([
                            ("isolated", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("mode", const_str("isolated_run")),
                    ])
                    .required(["mode"]),
                    properties_only([
                        ("lifetimeBoundTo", const_str("invocation")),
                        ("dataRoot", properties_only([
                            ("isolated", const_bool(true)),
                        ])),
                    ]),
                ),
            ])),
            ("arbitration", object([
                ("participated", boolean()),
                ("lock", enum_strs(&["profile_lock", "none"])
                .typed(TypeName::String)),
                ("observedBeforeLock", enum_strs(&["none", "active", "unknown"])
                .typed(TypeName::String)),
                ("observedAfterLock", enum_strs(&["none", "active", "unknown"])
                .typed(TypeName::String)),
                ("outcome", enum_strs(&["launch", "attach_existing", "fail_name_collision", "fail_lock_unavailable", "refuse_active_profile", "not_needed"])
                .typed(TypeName::String)),
                ("createdService", boolean()),
                ("collision", any_of(vec![
                    null_type(),
                    object([
                        ("detected", const_bool(true)),
                        ("existingInstanceId", def_ref("namespacedId")),
                        ("existingInstanceEpoch", integer()
                        .min(1)),
                        ("action", const_str("fail_with_existing_identity")),
                    ])
                    .required(["detected", "existingInstanceId", "existingInstanceEpoch", "action"])
                    .closed(),
                ])
                .describe("撞名：后到者必须明确失败并给出既有实例身份，不接管、不双写。")),
            ])
            .required(["participated", "lock", "observedBeforeLock", "observedAfterLock", "outcome", "createdService"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("outcome", const_str("fail_name_collision")),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("collision", object_bare()),
                        ("createdService", const_bool(false)),
                    ])
                    .required(["collision"]),
                ),
            ])
            .describe("锁内检查-启动-再检查。observedBeforeLock=none 之后仍必须再检查一次：赢家启动时可能已被别人抢先。")),
            ("attachRef", object([
                ("phase", enum_strs(&["attached", "detached", "never_attached"])
                .typed(TypeName::String)),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", integer()
                .min(1)),
                ("cursorEpoch", integer()
                .min(1)),
                ("cursorState", enum_strs(&["current", "epoch_changed", "cursor_expired"])
                .typed(TypeName::String)),
            ])
            .required(["phase", "instanceId", "instanceEpoch", "cursorEpoch"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("phase", const_str("attached")),
                    ])
                    .required(["phase"]),
                    properties_only([
                        ("cursorState", const_str("current")),
                    ])
                    .required(["cursorState"]),
                ),
            ])
            .describe("游标与订阅绑定 epoch；epoch 不符必须重附着，不能静默继续。")),
            ("clientRecord", object([
                ("clientId", def_ref("namespacedId")),
                ("consumerKind", enum_strs(&["desktop_ui", "cli", "headless", "island", "dsh_bridge", "scheduler"])
                .typed(TypeName::String)),
                ("lifespan", enum_strs(&["long_lived", "short_lived", "one_shot"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["running", "exited"])
                .typed(TypeName::String)),
                ("role", enum_strs(&["launcher", "attacher", "observer"])
                .typed(TypeName::String)),
                ("attach", def_ref("attachRef")),
                ("arbitration", def_ref("arbitration")),
            ])
            .required(["clientId", "consumerKind", "lifespan", "state", "role", "attach", "arbitration"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("attach", properties_only([
                            ("phase", const_str("attached")),
                        ])
                        .required(["phase"])),
                    ])
                    .required(["attach"]),
                    properties_only([
                        ("state", const_str("running")),
                    ]),
                ),
            ])
            .describe("客户端没有 owner 字段：结构上不可能把客户端写成服务 owner（additionalProperties:false）。")),
            ("leaseRecord", object([
                ("leaseId", def_ref("namespacedId")),
                ("profileId", def_ref("profileId")),
                ("holderKind", enum_strs(&["desktop_ui_session", "cli_session", "background_task", "isolated_run"])
                .typed(TypeName::String)),
                ("holderClientId", def_ref("namespacedId")),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", integer()
                .min(1)),
                ("state", enum_strs(&["active", "disconnected", "expired", "released"])
                .typed(TypeName::String)),
                ("grantedAt", def_ref("timestamp")),
                ("expiresAt", def_ref("timestamp")),
                ("heartbeatIntervalMs", integer()
                .min(100)),
                ("graceMs", integer()
                .min(0)),
                ("renewedAt", def_ref("timestamp")),
                ("releasedAt", any_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("releaseReason", any_of(vec![
                    enum_strs(&["heartbeat_timeout", "holder_disconnect", "server_shutdown", "epoch_change", "user_release", "sleep_resume_rehandshake"])
                    .typed(TypeName::String),
                    null_type(),
                ])),
                ("disconnectedSince", any_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("reattach", any_of(vec![
                    null_type(),
                    object([
                        ("fromLeaseId", def_ref("namespacedId")),
                        ("outcome", enum_strs(&["new_lease_granted", "resume_same_lease_forbidden"])
                        .typed(TypeName::String)),
                        ("epochCheck", enum_strs(&["matched", "epoch_changed"])
                        .typed(TypeName::String)),
                    ])
                    .required(["fromLeaseId", "outcome"])
                    .closed(),
                ])),
                ("statusQuery", any_of(vec![
                    null_type(),
                    object([
                        ("queriedBy", def_ref("namespacedId")),
                        ("answerable", const_bool(true)),
                        ("observedState", enum_strs(&["active", "disconnected", "expired", "released"])
                        .typed(TypeName::String)),
                    ])
                    .required(["queriedBy", "answerable", "observedState"])
                    .closed(),
                ])),
            ])
            .required(["leaseId", "profileId", "holderKind", "holderClientId", "instanceId", "instanceEpoch", "state", "grantedAt", "expiresAt", "heartbeatIntervalMs", "graceMs", "renewedAt", "releasedAt", "releaseReason", "disconnectedSince"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("state", enum_strs(&["expired", "released"])),
                    ])
                    .required(["state"]),
                    properties_only([
                        ("releasedAt", def_ref("timestamp")),
                        ("releaseReason", string()),
                    ])
                    .required(["releasedAt", "releaseReason"]),
                ),
                when(
                    properties_only([
                        ("state", enum_strs(&["active", "disconnected"])),
                    ])
                    .required(["state"]),
                    properties_only([
                        ("releasedAt", null_type()),
                        ("releaseReason", null_type()),
                    ]),
                ),
                when(
                    properties_only([
                        ("state", const_str("disconnected")),
                    ])
                    .required(["state"]),
                    properties_only([
                        ("disconnectedSince", def_ref("timestamp")),
                    ])
                    .required(["disconnectedSince"]),
                ),
                when(
                    properties_only([
                        ("state", const_str("active")),
                    ])
                    .required(["state"]),
                    properties_only([
                        ("disconnectedSince", null_type()),
                    ]),
                ),
            ])
            .describe("远程 lease：ID + 期限 + 心跳续期 + 断线释放 + 状态查询 + 重新附着。旧案的内存活体租约不能原样跨进程。")),
            ("processAttribution", object([
                ("basis", enum_strs(&["supervised_handle", "not_owned"])
                .typed(TypeName::String)),
                ("diagnostics", object([
                    ("createdBy", enum_strs(&["service_self", "external"])
                    .typed(TypeName::String)),
                    ("commandLine", string()
                    .nullable()),
                    ("pid", integer()
                    .nullable()
                    .min(1)),
                    ("pidReusePossible", const_bool(true)),
                    ("usedForTermination", const_bool(false)),
                    ("identityCheck", enum_strs(&["handle_identity", "start_time_plus_image", "none"])
                    .typed(TypeName::String)),
                ])
                .required(["commandLine", "pidReusePossible", "usedForTermination", "createdBy"])
                .closed()),
            ])
            .required(["basis", "diagnostics"])
            .closed()
            .describe("归属以受监督创建句柄为准。命令行/PID 只能出现在 diagnostics 里，且不得用于终止决策。外部进程是我们没有句柄的，只能声明 not_owned。")),
            ("jobDiscipline", object([
                ("jobName", string()
                .min_len(1)
                .max_len(200)),
                ("killOnJobClose", const_bool(true)),
                ("triggerCondition", const_str("last_job_handle_closed")),
                ("parentExitTriggersKill", const_bool(false)),
                ("handleInheritable", const_bool(false)),
                ("handleHolders", array_of(
                    object([
                        ("holderKind", const_str("service_self")),
                        ("note", string()
                        .min_len(1)
                        .max_len(200)),
                    ])
                    .required(["holderKind", "note"])
                    .closed(),
                )
                .min_items(1)
                .max_items(1)
                .describe("恰好一个持有者：服务自身。第二个持有者（监督进程或继承句柄的成员）会让 KILL_ON_JOB_CLOSE 失效。")),
                ("nested", boolean()),
                ("breakawayPolicy", enum_strs(&["deny", "allow_whitelisted"])
                .typed(TypeName::String)),
                ("breakawayAllowedRoles", array_of(
                    string()
                    .min_len(1),
                )),
            ])
            .required(["jobName", "killOnJobClose", "triggerCondition", "parentExitTriggersKill", "handleInheritable", "handleHolders", "nested", "breakawayPolicy"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("breakawayPolicy", const_str("allow_whitelisted")),
                    ])
                    .required(["breakawayPolicy"]),
                    properties_only([
                        ("breakawayAllowedRoles", Node::default()
                        .min_items(1)),
                    ])
                    .required(["breakawayAllowedRoles"]),
                ),
                when(
                    properties_only([
                        ("breakawayPolicy", const_str("deny")),
                    ])
                    .required(["breakawayPolicy"]),
                    properties_only([
                        ("breakawayAllowedRoles", Node::default()
                        .max_items(0)),
                    ]),
                ),
            ])
            .describe("KILL_ON_JOB_CLOSE 的触发者是最后一个 job handle 关闭，不是父进程退出。句柄不得可继承、不得被子进程保活。")),
            ("jobMember", object([
                ("memberId", def_ref("namespacedId")),
                ("pid", integer()
                .min(1)),
                ("role", string()
                .min_len(1)
                .max_len(64)),
                ("membership", enum_strs(&["job_member", "external_untracked", "breakaway_escaped"])
                .typed(TypeName::String)),
                ("attribution", def_ref("processAttribution")),
            ])
            .required(["memberId", "pid", "role", "membership", "attribution"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("membership", const_str("job_member")),
                    ])
                    .required(["membership"]),
                    properties_only([
                        ("attribution", properties_only([
                            ("basis", const_str("supervised_handle")),
                            ("diagnostics", properties_only([
                                ("createdBy", const_str("service_self")),
                            ])),
                        ])),
                    ])
                    .required(["attribution"]),
                ),
                when(
                    properties_only([
                        ("membership", const_str("external_untracked")),
                    ])
                    .required(["membership"]),
                    properties_only([
                        ("attribution", properties_only([
                            ("basis", const_str("not_owned")),
                            ("diagnostics", properties_only([
                                ("createdBy", const_str("external")),
                            ])),
                        ])),
                    ])
                    .required(["attribution"]),
                ),
            ])),
            ("terminationPlan", object([
                ("order", array_bare()
                .prefix_items(vec![
                    const_str("graceful"),
                    const_str("force"),
                ])
                .items(
                    bool_schema(false),
                )
                .min_items(2)
                .max_items(2)),
                ("gracefulTimeoutMs", integer()
                .min(1)),
                ("gracefulSignal", enum_strs(&["ctrl_break", "wm_close", "rpc_stop", "none"])
                .typed(TypeName::String)),
                ("forceApplied", boolean()),
                ("evidence", object([
                    ("gracefulExited", boolean()),
                    ("elapsedMs", integer()
                    .min(0)),
                    ("forcedMembers", array_of(
                        def_ref("namespacedId"),
                    )),
                ])
                .required(["gracefulExited", "elapsedMs"])
                .closed()),
            ])
            .required(["order", "gracefulTimeoutMs", "gracefulSignal", "forceApplied", "evidence"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("forceApplied", const_bool(true)),
                    ])
                    .required(["forceApplied"]),
                    properties_only([
                        ("evidence", properties_only([
                            ("gracefulExited", const_bool(false)),
                        ])
                        .required(["elapsedMs"])),
                    ]),
                ),
            ])
            .describe("优雅在前、强杀在后；forceApplied 必须由超时证据支撑。")),
            ("supervisionRecord", object([
                ("supervisionId", def_ref("namespacedId")),
                ("supervisedBy", object([
                    ("role", enum_strs(&["harness_service", "isolated_run_owner"])
                    .typed(TypeName::String)),
                    ("instanceId", def_ref("namespacedId")),
                    ("instanceEpoch", integer()
                    .min(1)),
                ])
                .required(["role", "instanceId", "instanceEpoch"])
                .closed()),
                ("job", def_ref("jobDiscipline")),
                ("members", array_of(
                    def_ref("jobMember"),
                )),
                ("termination", def_ref("terminationPlan")),
            ])
            .required(["supervisionId", "supervisedBy", "job", "members", "termination"])
            .closed()),
            ("userActionRecord", object([
                ("actionId", def_ref("namespacedId")),
                ("action", enum_strs(&["close_window", "minimize_to_tray", "exit_presentation", "exit_product", "logoff", "sleep", "resume", "update_restart"])
                .typed(TypeName::String)),
                ("at", def_ref("timestamp")),
                ("mode", def_ref("profileMode")),
                ("serviceInstanceId", def_ref("namespacedId")),
                ("observed", object([
                    ("servicePhaseAfter", def_ref("servicePhase")),
                    ("detachedOnly", boolean()),
                    ("handshakeAfterResume", boolean()),
                    ("tasksPreserved", array_of(
                        def_ref("namespacedId"),
                    )),
                ])
                .required(["servicePhaseAfter", "detachedOnly", "tasksPreserved"])
                .closed()),
            ])
            .required(["actionId", "action", "at", "mode", "serviceInstanceId", "observed"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("action", const_str("resume")),
                    ])
                    .required(["action"]),
                    properties_only([
                        ("observed", properties_only([
                            ("handshakeAfterResume", const_bool(true)),
                        ])
                        .required(["handshakeAfterResume"])),
                    ])
                    .required(["observed"]),
                ),
            ])
            .describe("关窗、收托盘、退出桌面呈现、退出产品、注销、休眠、唤醒、更新分别是八种语义，不得合并成「退出」。")),
            ("phaseEvent", object([
                ("eventId", def_ref("namespacedId")),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", integer()
                .min(1)),
                ("at", def_ref("timestamp")),
                ("fromPhase", any_of(vec![
                    def_ref("servicePhase"),
                    const_str("none"),
                ])),
                ("toPhase", def_ref("servicePhase")),
                ("cause", enum_strs(&["start_complete", "start_failed", "stop_requested", "drain_complete", "settle_complete", "graceful_exit", "force_killed", "logoff", "user_stop", "product_exit", "update_restart"])
                .typed(TypeName::String)),
                ("evidence", object([
                    ("executionQuiescent", boolean()),
                    ("unknownSideEffects", integer()
                    .min(0)),
                    ("reconciledOperations", array_of(
                        def_ref("namespacedId"),
                    )),
                    ("eventDigest", def_ref("sha256")),
                ])
                .closed()),
            ])
            .required(["eventId", "instanceId", "instanceEpoch", "at", "fromPhase", "toPhase", "cause"])
            .closed()
            .and_all_of(vec![
                any_of(vec![
                    properties_only([
                        ("fromPhase", const_str("none")),
                        ("toPhase", const_str("starting")),
                    ])
                    .describe("none→starting"),
                    properties_only([
                        ("fromPhase", const_str("starting")),
                        ("toPhase", const_str("active")),
                        ("cause", const_str("start_complete")),
                    ])
                    .describe("starting→active"),
                    properties_only([
                        ("fromPhase", const_str("starting")),
                        ("toPhase", const_str("settled")),
                        ("cause", const_str("start_failed")),
                    ])
                    .describe("starting→settled：只用于启动失败后的清理与静止断言"),
                    properties_only([
                        ("fromPhase", const_str("active")),
                        ("toPhase", const_str("draining")),
                        ("cause", enum_strs(&["stop_requested", "product_exit", "logoff", "update_restart", "user_stop"])),
                    ])
                    .describe("active→draining：用户停止/产品退出/注销/更新重启触发"),
                    properties_only([
                        ("fromPhase", const_str("active")),
                        ("toPhase", const_str("settled")),
                        ("cause", const_str("force_killed")),
                    ])
                    .describe("active→settled：只用于强制终止，跳过 draining 但不得跳过静止断言"),
                    properties_only([
                        ("fromPhase", const_str("draining")),
                        ("toPhase", const_str("settled")),
                        ("cause", enum_strs(&["settle_complete", "force_killed"])),
                    ])
                    .describe("draining→settled：正常收口或收口中被强杀"),
                    properties_only([
                        ("fromPhase", const_str("settled")),
                        ("toPhase", const_str("closed")),
                        ("cause", enum_strs(&["graceful_exit", "force_killed"])),
                    ])
                    .describe("settled→closed：唯一进入 closed 的通道"),
                ])
                .describe("fromPhase/toPhase/cause 只允许这些组合；其余一律结构违规。"),
                when(
                    properties_only([
                        ("toPhase", const_str("settled")),
                    ]),
                    properties_only([
                        ("evidence", properties_only([
                            ("executionQuiescent", const_bool(true)),
                        ])
                        .required(["executionQuiescent", "unknownSideEffects"])),
                    ])
                    .required(["evidence"]),
                )
                .describe("进入 settled 的那一刻必须留下执行静止证据。"),
            ])
            .describe("一条相位推进事件。合法 (fromPhase,toPhase,cause) 三元组由 allOf 表强制：closed 永远只能从 settled 进入，启动失败与强杀各自以 starting→settled(start_failed) / active|draining→settled(force_killed) 表达；任何 toPhase=settled 的事件必须自带执行静止证据（executionQuiescent=true + unknownSideEffects 计数）。")),
        ],
    )
}
