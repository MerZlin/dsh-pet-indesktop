//! The contract half of the capability snapshot (P1-10): what each offered tool promises
//! about a failed call, about the shape of its output, about a truncated answer, and about
//! running with no interface.
//!
//! The snapshot already told the model which tools exist and which the operator denies. It
//! said nothing about what a *failure* means — so the only safe habit was "never retry", and
//! the only useful one ("a read changed nothing, ask again") was unavailable — and nothing
//! about a tool that would wait for a person nobody can reach. Those facts are declared on
//! the tool ([`pet_kernel::ports::Tool::output_schema`],
//! [`pet_kernel::ports::Tool::full_result_hint`], [`pet_kernel::ports::Tool::without_ui`]) or
//! computed from its descriptor ([`pet_kernel::ports::ToolDescriptor::retry_semantics`]), so
//! nothing rendered here can disagree with what a tool declared.
//!
//! **Two parts, and only one of them is emitted today.** See [`Contracts`].
//!
//! **Rendered from the same `offered_tools` list the request is built from.** A tool the
//! model cannot call has no contract line: a contract for a refused tool describes a
//! capability this turn does not have, which is the defect (H0-A03) this section lives under.

use pet_kernel::ports::{RetrySemantics, ToolRegistry, WithoutUi};

/// What the capability snapshot can say about the tools it offers.
pub struct Contracts {
    /// What repeating a failed call to each tool means, one line, grouped by tier.
    ///
    /// **Rendered and tested, not yet emitted.** With the current 32-tool table it costs 621
    /// characters. The composed system message of
    /// `pet-harness/tests/h0_cont.rs::a01_the_model_receives_the_versioned_working_protocol`
    /// measures 4 841 characters after normalizing the workspace path, against the test's
    /// 5 000-character ceiling — 159 characters of room, so emitting this line here would
    /// exceed that guard by about 462 characters. The ceiling is a test budget for the
    /// composed system text, not a runtime configuration value, and weakening the assertion
    /// is not a saving. Putting the tier *inside* the existing "Tools offered in this turn"
    /// line would avoid the second copy of the names, but that line is parsed as a plain name
    /// list by `h0_cont::snapshot_tools` and compared with `ToolRegistry::names()`, so a
    /// `safe_to_retry: fs.read` there is a parse error, not a saving.
    ///
    /// What unblocks it: about 460 characters of headroom in the composed system message — a
    /// shorter base prompt, a shortened snapshot preamble, or an explicit prompt-budget
    /// decision by whoever owns the prompt.
    pub retry_line: Option<String>,
    /// The tools that declared something beyond the defaults, one line, or nothing at all.
    ///
    /// Costs zero bytes today: every production tool keeps the defaults (`None`, `None`,
    /// `Refuses`), and a default is not a byte the model needs — it is the absence of a
    /// promise, and it says so by silence. A tool that declares an output shape, a truncation
    /// address or an interface-free mode adds one clause naming that tool.
    pub declaration_line: Option<String>,
}

impl Contracts {
    /// The lines the snapshot carries, in order. Empty when no tool was offered.
    pub fn emitted(&self) -> Vec<String> {
        self.declaration_line.iter().cloned().collect()
    }
}

/// Renders both parts for the tools this turn offers.
pub fn contracts(tools: &ToolRegistry, offered: &[String]) -> Contracts {
    let resolved: Vec<_> = offered.iter().filter_map(|name| tools.get(name)).collect();
    if resolved.is_empty() {
        return Contracts {
            retry_line: None,
            declaration_line: None,
        };
    }

    // -- what repeating a failed call means -----------------------------------
    //
    // The three tiers are named so the model can tell a harmless repeat from a second side
    // effect, and the tools are grouped under them so the cost is one line rather than one
    // per tool.
    let mut safe = Vec::new();
    let mut reconcile = Vec::new();
    let mut never = Vec::new();
    for tool in &resolved {
        let descriptor = tool.descriptor();
        match descriptor.retry_semantics() {
            RetrySemantics::SafeToRetry => safe.push(descriptor.name),
            RetrySemantics::RetryAfterReconcile => reconcile.push(descriptor.name),
            RetrySemantics::NeverRetry => never.push(descriptor.name),
        }
    }
    let mut tiers = Vec::new();
    for (names, tier) in [
        (&safe, RetrySemantics::SafeToRetry),
        (&reconcile, RetrySemantics::RetryAfterReconcile),
        (&never, RetrySemantics::NeverRetry),
    ] {
        if names.is_empty() {
            continue;
        }
        tiers.push(format!(
            "{} ({}) = {}",
            tier.as_str(),
            tier.gloss(),
            names.join(", ")
        ));
    }
    let retry_line = if tiers.is_empty() {
        None
    } else {
        Some(format!(
            "- If a tool call fails or its result never arrives, this is what repeating it \
             means: {}",
            tiers.join("; ")
        ))
    };

    // -- what each tool declared beyond the defaults ---------------------------
    let mut declared = Vec::new();
    for tool in &resolved {
        let mut facts = Vec::new();
        if tool.output_schema().is_some() {
            facts.push("outputSchema=declared".to_string());
        }
        if let Some(hint) = tool.full_result_hint() {
            facts.push(format!(
                "truncation={} fullResult={}",
                hint.truncated_at, hint.full_result
            ));
        }
        if tool.without_ui() != WithoutUi::Refuses {
            facts.push(format!("withoutUi={}", tool.without_ui().as_str()));
        }
        if !facts.is_empty() {
            declared.push(format!("{} — {}", tool.descriptor().name, facts.join(", ")));
        }
    }
    let declaration_line = if declared.is_empty() {
        None
    } else {
        Some(format!(
            "- Tool declarations beyond the defaults (a tool that declares nothing about its \
             output shape promises none; one that declares nothing about an interface refuses \
             without one): {}",
            declared.join("; ")
        ))
    };

    Contracts {
        retry_line,
        declaration_line,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    use pet_kernel::event::{EffectClass, RiskLevel};
    use pet_kernel::ports::{
        ApprovalRequirement, BoxFut, FullResultHint, PreparedCall, RecheckOutcome, Tool,
        ToolContext, ToolDescriptor, ToolError, ToolExecution,
    };
    use pet_kernel::CancelToken;
    use serde_json::{json, Value};

    struct Probe {
        descriptor: ToolDescriptor,
        schema: Option<Value>,
        hint: Option<FullResultHint>,
        without_ui: WithoutUi,
    }

    impl Probe {
        fn new(
            name: &str,
            effect_class: EffectClass,
            read_only: bool,
            concurrent_safe: bool,
        ) -> Probe {
            Probe {
                descriptor: ToolDescriptor {
                    name: name.to_string(),
                    implementation_version: "1".to_string(),
                    effect_class,
                    risk_level: RiskLevel::Low,
                    read_only,
                    concurrent_safe,
                    timeout_ms: 1_000,
                    max_output_bytes: 1024,
                    approval_requirement: ApprovalRequirement::None,
                    description: name.to_string(),
                    parameters: json!({"type": "object"}),
                },
                schema: None,
                hint: None,
                without_ui: WithoutUi::Refuses,
            }
        }

        fn declaring(mut self, schema: Option<Value>) -> Probe {
            self.schema = schema;
            self
        }

        fn with_hint(mut self, hint: FullResultHint) -> Probe {
            self.hint = Some(hint);
            self
        }

        fn with_ui(mut self, without_ui: WithoutUi) -> Probe {
            self.without_ui = without_ui;
            self
        }
    }

    impl Tool for Probe {
        fn descriptor(&self) -> ToolDescriptor {
            self.descriptor.clone()
        }

        fn output_schema(&self) -> Option<Value> {
            self.schema.clone()
        }

        fn full_result_hint(&self) -> Option<FullResultHint> {
            self.hint.clone()
        }

        fn without_ui(&self) -> WithoutUi {
            self.without_ui
        }

        fn prepare(
            &self,
            _arguments: &Value,
            _ctx: &ToolContext,
        ) -> Result<PreparedCall, ToolError> {
            Err(ToolError::internal("not used"))
        }

        fn recheck(
            &self,
            _prepared: &PreparedCall,
            _ctx: &ToolContext,
        ) -> Result<RecheckOutcome, ToolError> {
            Ok(RecheckOutcome::proceed())
        }

        fn execute<'a>(
            &'a self,
            _prepared: &'a PreparedCall,
            _ctx: ToolContext,
            _cancel: CancelToken,
        ) -> BoxFut<'a, ToolExecution> {
            Box::pin(async { ToolExecution::succeeded("ok", Vec::new()) })
        }
    }

    fn registry(tools: Vec<Probe>) -> (ToolRegistry, Vec<String>) {
        let mut registry = ToolRegistry::new();
        let mut names = Vec::new();
        for tool in tools {
            names.push(tool.descriptor.name.clone());
            registry.register(Arc::new(tool));
        }
        (registry, names)
    }

    #[test]
    fn the_three_retry_tiers_are_readable_from_the_rendered_contract() {
        let (registry, offered) = registry(vec![
            Probe::new("fs.read", EffectClass::Read, true, true),
            Probe::new("net.fetch", EffectClass::Network, false, true),
            Probe::new("exec.run", EffectClass::Execute, false, false),
        ]);
        let contracts = contracts(&registry, &offered);
        let text = contracts
            .retry_line
            .clone()
            .expect("three tools, three tiers, one line");

        assert!(
            text.contains("safe_to_retry (a repeat writes nothing) = fs.read"),
            "the read-only tier has to name the tool it applies to: {text}"
        );
        assert!(
            text.contains(
                "retry_after_reconcile (read the previous attempt's outcome before \
                           repeating) = net.fetch"
            ),
            "the middle tier has to name the tool it applies to: {text}"
        );
        assert!(
            text.contains("never_retry (a repeat is a second side effect) = exec.run"),
            "the strict tier has to name the tool it applies to: {text}"
        );
        assert!(
            !text.contains('\n'),
            "the whole contract is one line, because the system message is re-sent on every \
             request: {text}"
        );
        assert!(
            contracts.declaration_line.is_none(),
            "nothing was declared beyond the defaults, so nothing is stated about them"
        );
    }

    #[test]
    fn declared_values_appear_and_defaults_do_not() {
        let (registry, offered) = registry(vec![
            Probe::new("fs.read", EffectClass::Read, true, true).declaring(Some(
                json!({"type": "object", "properties": {"content": {}}}),
            )),
            Probe::new("exec.run", EffectClass::Execute, false, false)
                .with_ui(WithoutUi::UsesDeclaredDefault),
            Probe::new("fs.list", EffectClass::Read, true, true).with_hint(FullResultHint {
                truncated_at: "truncated.atBytes".to_string(),
                full_result: "truncated.fullRef".to_string(),
            }),
            // Declares nothing: no output shape, no hint, and the default `Refuses`.
            Probe::new("fs.stat", EffectClass::Read, true, true),
        ]);
        let contracts = contracts(&registry, &offered);
        let declarations = contracts
            .declaration_line
            .expect("three of the four tools declared something");

        assert!(
            declarations.contains("fs.read — outputSchema=declared"),
            "a declared output shape has to reach the snapshot: {declarations}"
        );
        assert!(
            declarations.contains("exec.run — withoutUi=uses_declared_default"),
            "a tool that can run with no interface has to say so in the snapshot: \
             {declarations}"
        );
        assert!(
            declarations.contains("truncated.atBytes")
                && declarations.contains("truncated.fullRef"),
            "the truncation position and the address of the complete result have to reach the \
             snapshot: {declarations}"
        );
        assert!(
            !declarations.contains("fs.stat"),
            "a tool that declared nothing must not be named in the declarations line: \
             {declarations}"
        );
        assert!(
            !declarations.contains("outputSchema=none")
                && !declarations.contains("withoutUi=refuses"),
            "a default must not be written into the snapshot: {declarations}"
        );
    }

    #[test]
    fn a_tool_outside_the_offered_list_has_no_contract() {
        let (registry, _) = registry(vec![Probe::new(
            "fs.write",
            EffectClass::Write,
            false,
            false,
        )]);
        let none = contracts(&registry, &[]);
        assert!(
            none.retry_line.is_none() && none.declaration_line.is_none(),
            "a turn that offers no tool states no contract: nothing is callable"
        );
        assert!(none.emitted().is_empty());
        let missing = contracts(&registry, &["missing.tool".to_string()]);
        assert!(
            missing.retry_line.is_none() && missing.declaration_line.is_none(),
            "a name the registry does not hold cannot contribute a contract"
        );
    }

    /// What the snapshot actually carries today: the declarations line, and only that. This
    /// pins the split documented on [`Contracts::retry_line`] so that a later change which
    /// starts emitting the retry line has to come with the prompt budget that pays for it.
    #[test]
    fn only_the_declarations_line_is_emitted_today() {
        let (registry, offered) = registry(vec![
            Probe::new("fs.read", EffectClass::Read, true, true)
                .declaring(Some(json!({"type": "object"}))),
            Probe::new("exec.run", EffectClass::Execute, false, false),
        ]);
        let contracts = contracts(&registry, &offered);
        assert!(contracts.retry_line.is_some(), "the retry line is rendered");
        assert_eq!(contracts.emitted().len(), 1);
        assert_eq!(
            contracts.emitted()[0],
            contracts.declaration_line.clone().expect("declared")
        );
    }
}
