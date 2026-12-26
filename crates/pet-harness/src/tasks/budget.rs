//! Shared request ledger: always metered, bounded only by the turn policy.

use std::collections::BTreeMap;

use pet_kernel::ports::ParentBudgetFacts;
use serde::{Deserialize, Serialize};

use crate::tasks::model::TaskId;

/// A charge the pool refused. Refusal is not an error path to swallow: the child's next
/// request is the thing that must not happen, and the caller reports the number it wanted.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BudgetError {
    pub requested: u64,
    pub available: u64,
    #[serde(default)]
    pub accounting_overflow: bool,
}

impl BudgetError {
    pub fn exhausted(&self) -> bool {
        !self.accounting_overflow && self.available == 0
    }

    pub fn message(&self) -> String {
        if self.accounting_overflow {
            return "the task request ledger cannot represent this commitment".into();
        }
        format!(
            "the task budget is spent: {} more request(s) were wanted, {} left in the pool",
            self.requested, self.available
        )
    }
}

/// A read-only view of the ledger, for reports and for the fold's `budgetSpent`.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SpendLedger {
    pub limit: Option<u64>,
    pub work_request_limit: Option<u64>,
    pub parent_wrap_up: bool,
    #[serde(skip)]
    pub(crate) legacy_available: Option<u64>,
    pub spent: u64,
    pub parent_spent: Option<u64>,
    pub spent_by_child: BTreeMap<TaskId, u64>,
    pub reserved_by_child: BTreeMap<TaskId, u64>,
}

impl SpendLedger {
    pub(super) fn mode(&self) -> &'static str {
        if self.limit.is_some() {
            "finite"
        } else {
            "unbounded"
        }
    }

    pub(super) fn audit_detail(&self, owner: &str, released: u64) -> serde_json::Value {
        serde_json::json!({
            "version": 2, "budgetMode": self.mode(), "turnId": owner,
            "workRequestLimit": self.work_request_limit, "poolRequestLimit": self.limit,
            "available": self.available(), "spent": self.spent, "parentSpent": self.parent_spent,
            "spentByChild": self.spent_by_child, "parentWrapUp": self.parent_wrap_up,
            "released": released,
        })
    }

    pub(super) fn from_audit(row: &serde_json::Value) -> Option<Self> {
        let limit = row["poolRequestLimit"].as_u64();
        let modern = row["version"].as_u64() == Some(2);
        if limit.is_none()
            && !(modern
                && row["budgetMode"] == "unbounded"
                && row
                    .get("poolRequestLimit")
                    .is_some_and(serde_json::Value::is_null))
        {
            return None;
        }
        Some(Self {
            limit,
            work_request_limit: row["workRequestLimit"].as_u64(),
            spent: row["spent"].as_u64()?,
            parent_spent: row["parentSpent"].as_u64(),
            parent_wrap_up: row["parentWrapUp"].as_bool().unwrap_or(false),
            spent_by_child: serde_json::from_value(row["spentByChild"].clone()).ok()?,
            reserved_by_child: BTreeMap::new(),
            legacy_available: if modern {
                None
            } else {
                row["available"].as_u64()
            },
        })
    }

    pub fn child_spent(&self, task_id: &str) -> u64 {
        self.spent_by_child.get(task_id).copied().unwrap_or(0)
    }

    pub fn child_reserved(&self, task_id: &str) -> u64 {
        self.reserved_by_child.get(task_id).copied().unwrap_or(0)
    }

    /// Requests still held for children that have not settled. Derived from the one per-child
    /// map so the ledger, refusal facts and the task-list projection cannot drift apart.
    pub fn reserved_total(&self) -> u64 {
        self.reserved_by_child.values().sum::<u64>()
    }

    /// Everything the pool has committed: what was spent plus what is still held for
    /// children that have not finished. This is the number that must never exceed the limit.
    pub fn committed(&self) -> u64 {
        self.spent + self.reserved_total()
    }

    /// What a new child could still be given.
    pub fn available(&self) -> Option<u64> {
        self.legacy_available.or_else(|| {
            self.work_request_limit.or(self.limit).map(|limit| {
                limit.saturating_sub(self.committed() - u64::from(self.parent_wrap_up))
            })
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RequestBound {
    Unbounded,
    Work(u64),
    /// A standalone scope with no special parent delivery allowance.
    Exact(u64),
}

impl RequestBound {
    pub fn from_work(limit: Option<u64>) -> Result<Self, String> {
        match limit {
            Some(u64::MAX) => Err("work request limit leaves no room for parent wrap-up".into()),
            Some(limit) => Ok(Self::Work(limit)),
            None => Ok(Self::Unbounded),
        }
    }

    fn work_limit(self) -> Option<u64> {
        match self {
            Self::Unbounded => None,
            Self::Work(limit) | Self::Exact(limit) => Some(limit),
        }
    }

    pub fn limit(self) -> Option<u64> {
        match self {
            Self::Work(limit) => Some(limit.checked_add(1).expect("validated work limit")),
            _ => self.work_limit(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BudgetPool {
    bound: RequestBound,
    owner: String,
    spent_by_child: BTreeMap<TaskId, u64>,
    reserved_by_child: BTreeMap<TaskId, u64>,
    parent_spent: u64,
    parent_wrap_up: bool,
}

impl BudgetPool {
    pub fn new(owner: impl Into<String>, limit: u64) -> Self {
        Self::with_bound(owner, RequestBound::Exact(limit))
    }

    pub(super) fn with_bound(owner: impl Into<String>, bound: RequestBound) -> Self {
        Self {
            bound,
            owner: owner.into(),
            spent_by_child: BTreeMap::new(),
            reserved_by_child: BTreeMap::new(),
            parent_spent: 0,
            parent_wrap_up: false,
        }
    }

    pub fn bound(&self) -> RequestBound {
        self.bound
    }

    pub fn owner(&self) -> &str {
        &self.owner
    }

    pub fn limit(&self) -> Option<u64> {
        self.bound.limit()
    }

    fn spent_total(&self) -> u64 {
        self.parent_spent + self.spent_by_child.values().sum::<u64>()
    }

    fn reserved_total(&self) -> u64 {
        self.reserved_by_child.values().sum::<u64>()
    }

    fn committed(&self) -> u64 {
        self.spent_total() + self.reserved_total()
    }

    pub fn available(&self) -> Option<u64> {
        self.bound
            .work_limit()
            .map(|limit| limit - (self.committed() - u64::from(self.parent_wrap_up)))
    }

    fn check_commitment(&self, additional: u64) -> Result<(), BudgetError> {
        self.committed()
            .checked_add(additional)
            .ok_or(BudgetError {
                requested: additional,
                available: 0,
                accounting_overflow: true,
            })?;
        Ok(())
    }

    fn exhausted(requested: u64) -> BudgetError {
        BudgetError {
            requested,
            available: 0,
            accounting_overflow: false,
        }
    }

    pub fn reserve(&mut self, task_id: &str, asked: u64) -> Result<u64, BudgetError> {
        let granted = match self.available() {
            Some(0) => return Err(Self::exhausted(asked)),
            Some(available) => asked.min(available),
            None => asked,
        };
        self.check_commitment(granted)?;
        *self.reserved_by_child.entry(task_id.into()).or_default() += granted;
        Ok(granted)
    }

    pub fn charge(&mut self, task_id: &str) -> Result<(), BudgetError> {
        match self.reserved_by_child.get_mut(task_id) {
            Some(held) if *held > 0 => *held -= 1,
            _ => self.check_work_charge()?,
        }
        *self.spent_by_child.entry(task_id.into()).or_default() += 1;
        Ok(())
    }

    fn check_work_charge(&self) -> Result<(), BudgetError> {
        if self.available() == Some(0) {
            return Err(Self::exhausted(1));
        }
        self.check_commitment(1)
    }

    pub fn charge_parent(&mut self) -> Result<(), BudgetError> {
        self.check_work_charge()?;
        self.parent_spent += 1;
        Ok(())
    }

    pub(crate) fn charge_parent_wrap_up(&mut self) -> Result<(), BudgetError> {
        if !matches!(self.bound, RequestBound::Work(_)) {
            return self.charge_parent();
        }
        if self.parent_wrap_up {
            return Err(Self::exhausted(1));
        }
        self.check_commitment(1)?;
        self.parent_wrap_up = true;
        self.parent_spent += 1;
        Ok(())
    }

    /// Gives back what a child did not use. Returns the number returned; calling it twice
    /// returns 0 the second time, so a double settlement cannot invent budget.
    pub fn refund(&mut self, task_id: &str) -> u64 {
        self.reserved_by_child.remove(task_id).unwrap_or(0)
    }

    /// Returns every outstanding reservation (the parent turn ended). Spent stays spent.
    pub fn release_all(&mut self) -> u64 {
        let released = self.reserved_total();
        self.reserved_by_child.clear();
        released
    }

    pub fn spent_by(&self, task_id: &str) -> u64 {
        self.spent_by_child.get(task_id).copied().unwrap_or(0)
    }

    pub fn parent_spent(&self) -> u64 {
        self.parent_spent
    }

    pub fn ledger(&self) -> SpendLedger {
        SpendLedger {
            limit: self.limit(),
            work_request_limit: self.bound.work_limit(),
            parent_wrap_up: self.parent_wrap_up,
            legacy_available: None,
            spent: self.spent_total(),
            parent_spent: Some(self.parent_spent),
            spent_by_child: self.spent_by_child.clone(),
            reserved_by_child: self.reserved_by_child.clone(),
        }
    }

    /// The facts a refused dispatch carries back to the loop: the explicit request limit,
    /// parent/child spend, child reservations, the wrap-up slot, and the duty state's
    /// pending/queued child counts supplied by the task service.
    pub(crate) fn refusal_facts(
        &self,
        requested: u64,
        accounting_overflow: bool,
        pending_children: u64,
        queued_children: u64,
    ) -> ParentBudgetFacts {
        ParentBudgetFacts {
            owner: self.owner.clone(),
            work_request_limit: self.bound.work_limit(),
            pool_request_limit: self.limit(),
            parent_spent: self.parent_spent,
            child_spent: self.spent_by_child.values().copied().sum(),
            child_reserved: self.reserved_total(),
            spent_by_child: self.spent_by_child.clone(),
            reserved_by_child: self.reserved_by_child.clone(),
            parent_wrap_up: self.parent_wrap_up,
            pending_children,
            queued_children,
            requested,
            available: self.available().unwrap_or(0),
            accounting_overflow,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn two_children_cannot_each_spend_the_whole_pool() {
        let mut pool = BudgetPool::new("turn:t1", 3);
        // Both ask for the whole pool; the second gets what is left, never a second pool.
        assert_eq!(pool.reserve("task:a", 3).expect("granted"), 3);
        assert!(
            pool.reserve("task:b", 3).is_err(),
            "nothing is left to reserve"
        );
        // a spends all three; b is then refused at the pool boundary.
        for _ in 0..3 {
            pool.charge("task:a").expect("charged");
        }
        assert_eq!(pool.available(), Some(0));
        assert!(pool.charge("task:b").is_err());
        assert_eq!(pool.ledger().spent, 3);
        assert_eq!(pool.spent_by("task:b"), 0);
    }

    #[test]
    fn an_unused_reservation_goes_back() {
        let mut pool = BudgetPool::new("turn:t1", 4);
        assert_eq!(pool.reserve("task:a", 3).expect("granted"), 3);
        pool.charge("task:a").expect("charged");
        assert_eq!(pool.refund("task:a"), 2);
        assert_eq!(pool.available(), Some(3));
        assert_eq!(pool.spent_by("task:a"), 1);
        // A double settlement invents nothing.
        assert_eq!(pool.refund("task:a"), 0);
        assert_eq!(pool.available(), Some(3));
    }

    #[test]
    fn a_child_running_past_its_promise_is_still_bounded_by_the_pool() {
        let mut pool = BudgetPool::new("turn:t1", 2);
        assert_eq!(pool.reserve("task:a", 1).expect("granted"), 1);
        pool.charge("task:a").expect("charged from the reservation");
        // The reservation is gone, but the pool has one left and this child may take it.
        pool.charge("task:a").expect("charged from the pool");
        assert!(pool.charge("task:a").is_err(), "the pool is the ceiling");
        assert_eq!(pool.ledger().spent, 2);
    }

    #[test]
    fn the_parent_spends_from_the_same_pool() {
        let mut pool = BudgetPool::new("turn:t1", 2);
        pool.charge_parent().expect("parent request");
        assert_eq!(pool.reserve("task:a", 5).expect("granted"), 1);
        assert_eq!(pool.ledger().committed(), 2);
        assert_eq!(pool.ledger().parent_spent, Some(1));
    }

    #[test]
    fn a_parent_turns_pool_holds_its_work_cap_plus_the_one_wrap_up() {
        // The ceiling is the turn's, not the work cap's: a turn that reaches its cap is
        // still allowed one request with the tools withheld, and that request is charged.
        let mut pool = BudgetPool::with_bound("turn:t1", RequestBound::Work(2));
        assert_eq!(pool.limit(), Some(3));
        pool.charge_parent().expect("first work request");
        pool.charge_parent().expect("second work request");
        pool.charge_parent_wrap_up()
            .expect("the wrap-up the loop documents");
        assert_eq!(pool.available(), Some(0));
        // A fourth would be a second wrap-up, which the loop never grants.
        assert!(pool.charge_parent().is_err());
        assert_eq!(pool.parent_spent(), 3);
    }

    #[test]
    fn a_children_reservation_takes_room_from_the_parent_itself() {
        // This is the defect the parent entry point fixes: before it, a parent could spend
        // its whole ceiling *and* hand a child a second pool of the same size.
        let mut pool = BudgetPool::with_bound("turn:t1", RequestBound::Work(2));
        pool.charge_parent().expect("the parent's first request");
        assert_eq!(pool.reserve("task:a", 99).expect("granted"), 1);
        assert_eq!(
            pool.available(),
            Some(0),
            "the child's grant is the rest of the pool, not a second pool"
        );
        assert!(
            pool.charge_parent().is_err(),
            "an empty pool refuses the parent's next request before it is sent"
        );
        assert_eq!(pool.parent_spent(), 1, "a refused charge costs nothing");
    }
}
