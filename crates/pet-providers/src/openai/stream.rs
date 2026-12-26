use super::{
    absorb_line, bound_fault, FrameReader, LineBuffer, StreamAccumulator, StreamBounds,
    StreamFault, SSE_TERMINATOR,
};
use futures_util::StreamExt;
use pet_kernel::ports::ProviderSink;

/// Read one response without finalizing or dispatching tool calls. Dropping this
/// future releases the connection before a retry starts its backoff.
pub(super) async fn read(
    response: reqwest::Response,
    bounds: StreamBounds,
    accumulator: &mut StreamAccumulator,
    sink: &mut dyn ProviderSink,
) -> Result<(), StreamFault> {
    let mut stream = response.bytes_stream();
    let mut frames = FrameReader::with_terminator(SSE_TERMINATOR);
    let mut buffer = LineBuffer::new(bounds);
    while let Some(chunk) = stream.next().await {
        let chunk =
            chunk.map_err(|error| StreamFault::transport(error.without_url().to_string()))?;
        buffer.push(&chunk).map_err(|hit| bound_fault(&hit))?;
        while let Some(line) = buffer.next_line() {
            if absorb_line(&mut frames, accumulator, sink, &line) || accumulator.server_error {
                return Ok(());
            }
            buffer
                .check_event(&frames)
                .map_err(|hit| bound_fault(&hit))?;
        }
        buffer.check_tail().map_err(|hit| bound_fault(&hit))?;
    }
    if let Some(rest) = buffer.take_rest() {
        absorb_line(&mut frames, accumulator, sink, &rest);
    }
    Ok(())
}
