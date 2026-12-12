//! Why a response could not be completed, shared by every adapter.
//!
//! This type is the *shape* of a refusal, not a protocol rule: every adapter ends an answer
//! in one of three ways — the endpoint's body ended without saying the message was over, the
//! endpoint answered in a dialect this build cannot honour, or the answer completed and one
//! of its tool calls carried arguments that cannot be dispatched. Two adapters already wrote
//! this struct twice (H0-D2/W12-D2A); the third is where a second copy becomes a second
//! meaning, so it lives here and each adapter names its own fact.
//!
//! What is **not** here: which bytes made it a fault, and what the refusal says. Those are
//! the adapter's, and they stay next to the decoding that discovered them.

use pet_kernel::ports::{ProviderErrorClass, ProviderErrorStage};

use crate::transport::staged_failure;

/// Why a response could not be completed, with the class its error exit carries.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StreamFault {
    pub class: ProviderErrorClass,
    /// Which step this refusal came from (H0-A20): the class says how bad it is, this says
    /// where it happened, and only one of the two can be recovered from prose.
    pub stage: ProviderErrorStage,
    pub message: String,
}

impl StreamFault {
    /// The endpoint's body ended without saying the message did.
    pub(crate) fn transport(message: impl Into<String>) -> StreamFault {
        StreamFault {
            class: ProviderErrorClass::Transport,
            stage: ProviderErrorStage::Stream,
            message: staged_failure(ProviderErrorStage::Stream, message.into()),
        }
    }

    /// The endpoint answered, but not in a protocol this adapter can honour.
    pub(crate) fn protocol(message: impl Into<String>) -> StreamFault {
        StreamFault {
            class: ProviderErrorClass::Protocol,
            stage: ProviderErrorStage::Protocol,
            message: staged_failure(ProviderErrorStage::Protocol, message.into()),
        }
    }

    /// The answer completed and one of its tool calls carried arguments that are not a
    /// JSON object.
    ///
    /// Its own fault rather than [`StreamFault::protocol`] because the turn can do
    /// something about it: the prompt and the tools were fine, the model's own output was
    /// not. Which of "ask once more with a note" and "stop and say why" applies is the
    /// loop's call — it is the only layer that knows whether anything has been dispatched
    /// yet (`crates/pet-loop/src/lib.rs`, `malformed_call_retry_allowed`).
    pub(crate) fn malformed_call(message: impl Into<String>) -> StreamFault {
        StreamFault {
            class: ProviderErrorClass::MalformedToolCall,
            stage: ProviderErrorStage::Protocol,
            message: staged_failure(ProviderErrorStage::Protocol, message.into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_constructor_names_the_fact_it_carries() {
        let transport = StreamFault::transport("the body ended");
        assert_eq!(transport.class, ProviderErrorClass::Transport);
        assert_eq!(transport.stage, ProviderErrorStage::Stream);
        assert!(transport.message.starts_with("stream stage:"));

        let protocol = StreamFault::protocol("not a known event");
        assert_eq!(protocol.class, ProviderErrorClass::Protocol);
        assert_eq!(protocol.stage, ProviderErrorStage::Protocol);
        assert!(protocol.message.starts_with("protocol stage:"));

        // The one fault a turn can retry, which is why it has its own class.
        let malformed = StreamFault::malformed_call("arguments are not an object");
        assert_eq!(malformed.class, ProviderErrorClass::MalformedToolCall);
        assert_eq!(malformed.stage, ProviderErrorStage::Protocol);
    }
}
