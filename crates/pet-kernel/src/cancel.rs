//! Cancellation is a token, not a boolean field on a struct.
//!
//! Every long step (a provider stream, a tool execution, a finalization attempt)
//! takes one of these and must check it before it starts. That is the mechanism
//! behind "取消后不得再调用模型": a cancelled turn cannot reach a model call
//! because the call site refuses to run with a signalled token.

use std::future::Future;
use std::sync::{Arc, OnceLock};

use tokio::sync::Notify;

#[derive(Debug, Default)]
struct CancelState {
    parent: Option<Arc<CancelState>>,
    fact: OnceLock<(String, String)>,
    notify: Notify,
}

/// A cloneable cancellation handle. Cloning shares one state.
#[derive(Clone, Debug, Default)]
pub struct CancelToken {
    state: Arc<CancelState>,
}

impl CancelToken {
    pub fn new() -> CancelToken {
        CancelToken {
            state: Arc::new(CancelState::default()),
        }
    }

    pub fn child(&self) -> Self {
        Self {
            state: Arc::new(CancelState {
                parent: Some(self.state.clone()),
                ..CancelState::default()
            }),
        }
    }

    /// Signals cancellation. Returns `false` when the token was already
    /// cancelled: the first requester owns the recorded reason.
    pub fn cancel(&self, reason: &str, at: &str) -> bool {
        self.publish_cancel(reason, at, || {})
    }

    fn publish_cancel(&self, reason: &str, at: &str, before_publish: impl FnOnce()) -> bool {
        let fact = (reason.to_owned(), at.to_owned());
        before_publish();
        if self.state.fact.set(fact).is_err() {
            return false;
        }
        self.state.notify.notify_waiters();
        true
    }

    pub fn is_cancelled(&self) -> bool {
        self.request().is_some()
    }

    pub fn request(&self) -> Option<&(String, String)> {
        self.states().find_map(|state| state.fact.get())
    }

    pub fn reason(&self) -> Option<String> {
        self.request().map(|(reason, _)| reason.clone())
    }

    pub fn cancelled_at(&self) -> Option<String> {
        self.request().map(|(_, at)| at.clone())
    }

    fn states(&self) -> impl Iterator<Item = &CancelState> {
        std::iter::successors(Some(self.state.as_ref()), |state| state.parent.as_deref())
    }

    /// Resolves when the token is cancelled. Dropping the future does not
    /// cancel anything; the token is owned by the turn, not by the waiter.
    pub fn cancelled(&self) -> impl Future<Output = ()> + Send + 'static {
        let state = Arc::clone(&self.state);
        async move {
            let Some(parent) = state.parent.clone() else {
                return wait_for_signal(state).await;
            };
            let mut listeners: Vec<_> =
                std::iter::successors(Some(parent), |state| state.parent.clone())
                    .map(|state| Box::pin(wait_for_signal(state)))
                    .collect();
            let wait = wait_for_signal(state);
            tokio::pin!(wait);
            std::future::poll_fn(move |cx| {
                if wait.as_mut().poll(cx).is_ready()
                    || listeners
                        .iter_mut()
                        .any(|listener| listener.as_mut().poll(cx).is_ready())
                {
                    std::task::Poll::Ready(())
                } else {
                    std::task::Poll::Pending
                }
            })
            .await
        }
    }
}

async fn wait_for_signal(state: Arc<CancelState>) {
    loop {
        if state.fact.get().is_some() {
            return;
        }
        let notified = state.notify.notified();
        tokio::pin!(notified);
        if state.fact.get().is_some() {
            return;
        }
        notified.await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancellation_is_invisible_until_its_first_fact_is_complete() {
        let token = CancelToken::new();
        let (entered, reached) = std::sync::mpsc::channel();
        let (release, wait) = std::sync::mpsc::channel();
        let worker = token.clone();
        let thread = std::thread::spawn(move || {
            worker.publish_cancel("owner_destroy", "first", || {
                entered.send(()).unwrap();
                wait.recv().unwrap();
            })
        });
        reached.recv().unwrap();
        let saw_incomplete = token.is_cancelled();
        release.send(()).unwrap();
        assert!(thread.join().unwrap());
        assert!(!token.cancel("user_stop", "second"));
        assert!(
            !saw_incomplete,
            "cancellation visible before the first fact was written"
        );
        assert_eq!(token.reason().as_deref(), Some("owner_destroy"));
        assert_eq!(token.cancelled_at().as_deref(), Some("first"));
    }

    #[tokio::test]
    async fn cancel_is_observable_and_single_owner() {
        let token = CancelToken::new();
        assert!(!token.is_cancelled());
        assert!(token.cancel("user_stop", "2026-01-01T00:00:00.000Z"));
        assert!(!token.cancel("system_timeout", "2026-01-01T00:00:01.000Z"));
        assert!(token.is_cancelled());
        assert_eq!(token.reason().as_deref(), Some("user_stop"));
        token.cancelled().await;
    }

    #[tokio::test]
    async fn a_request_timeout_does_not_stop_the_turn_but_a_turn_stop_reaches_every_request() {
        let turn = CancelToken::new();
        let first = turn.child();
        let retry = turn.child();
        assert!(first.cancel("stream_idle_timeout", "2026-01-01T00:00:00.000Z"));
        assert!(!turn.is_cancelled());
        assert!(!retry.is_cancelled());
        let observed = retry.cancelled();
        assert!(turn.cancel("user_stop", "2026-01-01T00:00:01.000Z"));
        assert!(retry.is_cancelled());
        tokio::time::timeout(std::time::Duration::from_secs(1), observed)
            .await
            .unwrap();
        assert_eq!(retry.reason().as_deref(), Some("user_stop"));
    }

    #[tokio::test]
    async fn waiter_wakes_up_on_cancel() {
        let token = CancelToken::new();
        let waiter = {
            let token = token.clone();
            tokio::spawn(async move {
                token.cancelled().await;
                true
            })
        };
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        assert!(waiter.await.expect("waiter joins"));
    }
}
