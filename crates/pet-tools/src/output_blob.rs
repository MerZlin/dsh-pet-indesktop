use std::io::Read;

use pet_kernel::{BlobRef, Identity};

pub trait OutputBlob: Send + Sync {
    fn write_stream(
        &self,
        identity: &Identity,
        stream: &str,
        reader: &mut dyn Read,
    ) -> Result<BlobRef, String>;

    /// Lands one ordered chunk of a stream and answers where its bytes are.
    ///
    /// Separate from [`OutputBlob::write_stream`] because the two answer different questions:
    /// that one is the whole stream once it ended, this one is "the part that exists so far",
    /// so a log of a process that is still running can be paged instead of read from a preview.
    /// `offset` is where the chunk starts in the stream and `sequence` its place in the order;
    /// the store is content-addressed, so neither can be derived from the bytes.
    ///
    /// The default keeps a deployment that only stores complete streams working: it lands the
    /// chunk as a stream of its own. The offsets live in the caller's chunk list either way.
    fn write_chunk(
        &self,
        identity: &Identity,
        stream: &str,
        _sequence: u64,
        _offset: u64,
        bytes: &[u8],
    ) -> Result<BlobRef, String> {
        let mut cursor = bytes;
        self.write_stream(identity, stream, &mut cursor)
    }
}
