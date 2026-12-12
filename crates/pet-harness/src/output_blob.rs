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
    fn write_stream(
        &self,
        identity: &Identity,
        stream: &str,
        reader: &mut dyn Read,
    ) -> Result<BlobRef, String> {
        if identity.profile_id != self.0.profile_id() {
            return Err("output belongs to another profile".into());
        }
        let reference = self
            .0
            .blobs()
            .put_stream(reader)
            .map_err(|error| error.to_string())?;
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
        Ok(reference)
    }

    /// Lands one ordered chunk of a live log and references it.
    ///
    /// The event is what makes the bytes *reachable*: `blob.read` refuses a digest no record of
    /// this profile references, so a chunk that was written without one would be a reference a
    /// view could not page. The event also carries the offset, because a content-addressed store
    /// cannot answer "where in the stream is this" by itself.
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
        let reference = self.0.put_blob(bytes).map_err(|error| error.to_string())?;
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
        Ok(reference)
    }
}
