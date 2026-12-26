use pet_kernel::{event::Category, BlobRef, Identity};
use pet_store::{NewEvent, Store};
use serde_json::json;
use std::{
    io::Read,
    sync::atomic::{AtomicU64, Ordering},
};

static NEXT: AtomicU64 = AtomicU64::new(0);

/// One more background-log record id. The millisecond is the clock; the counter keeps two
/// writers inside the same millisecond from minting the same event id.
pub fn next_sequence() -> u64 {
    NEXT.fetch_add(1, Ordering::Relaxed)
}

pub struct StoreOutputBlob(pub Store);

impl pet_tools::output_blob::OutputBlob for StoreOutputBlob {
    /// Lands a whole stream and references it.
    ///
    /// The claim is [`Store::put_stream_owned`]'s: the bytes are hashed into a temporary file,
    /// the ownership lease is taken over their digest, and only then are they renamed to their
    /// content address — so the bytes are never collectable, from the moment they exist at the
    /// address to the moment the `background_output` event below names them. The claim ends with
    /// that event's commit and by nothing else; adopting it when the reference is returned would
    /// leave exactly the window this exists to close.
    fn write_stream(
        &self,
        identity: &Identity,
        stream: &str,
        reader: &mut dyn Read,
    ) -> Result<BlobRef, String> {
        if identity.profile_id != self.0.profile_id() {
            return Err("output belongs to another profile".into());
        }
        let chunk = self
            .0
            .put_stream_owned(reader)
            .map_err(|error| error.to_string())?;
        let reference = chunk.reference().clone();
        let key = next_sequence();
        self.0
            .append_events(vec![NewEvent::new(
                format!(
                    "event:background-output-{}-{key}",
                    pet_kernel::time::now_epoch_millis()
                ),
                Category::Branch,
                identity,
                json!({"kind":"background_output", "stream":stream, "outputRef":reference}),
            )])
            .map_err(|error| error.to_string())?;
        // The whole-stream event is durable now, so it keeps the bytes readable; a failed append
        // above dropped the claim with the error, leaving nothing pinned.
        chunk.adopt();
        Ok(reference)
    }

    /// Lands one ordered chunk of a live log and references it.
    ///
    /// The event is what makes the bytes *reachable*: `blob.read` refuses a digest no record of
    /// this profile references, so a chunk that was written without one would be a reference a
    /// view could not page. The event also carries the offset, because a content-addressed store
    /// cannot answer "where in the stream is this" by itself.
    ///
    /// The claim on the bytes is ended by that event's commit and by nothing else: adopting it
    /// when the reference is returned, rather than after the append, would leave the window the
    /// claim exists to cover — and a caller would be holding a reference the collection pass
    /// could already have invalidated.
    fn write_chunk(
        &self,
        identity: &Identity,
        stream: &str,
        sequence: u64,
        offset: u64,
        bytes: &[u8],
    ) -> Result<BlobRef, String> {
        if identity.profile_id != self.0.profile_id() {
            return Err("output belongs to another profile".into());
        }
        // Owned until the chunk event below names it: that event is what makes the bytes
        // reachable, so it must not be possible to collect them before it commits.
        let chunk = self
            .0
            .put_blob_owned(bytes)
            .map_err(|error| error.to_string())?;
        let reference = chunk.reference().clone();
        let key = next_sequence();
        self.0
            .append_events(vec![NewEvent::new(
                format!(
                    "event:background-log-{}-{key}",
                    pet_kernel::time::now_epoch_millis()
                ),
                Category::Branch,
                identity,
                json!({
                    "kind": "background_log_chunk",
                    "stream": stream,
                    "sequence": sequence,
                    "offset": offset,
                    "length": reference.total_bytes,
                    "outputRef": reference,
                }),
            )])
            .map_err(|error| error.to_string())?;
        // The chunk event is durable now, so it — not this handle — is what keeps the bytes
        // readable; ending the claim any earlier would leave them uncovered for the append.
        chunk.adopt();
        Ok(reference)
    }
}
