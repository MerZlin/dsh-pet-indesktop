use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{
    CapabilityState, ChatMessage, ImagePart, ToolMediaFact, VISION_BASIS_NATIVE,
};
use serde::{Deserialize, Serialize};

/// A file the submission names as input to the model itself, rather than as a file the
/// model is told about.
///
/// Only `image` exists today, and that is on purpose: a `.docx` or a `.pdf` is already in
/// the workspace and the model reaches it with a tool (the attachment path this product has
/// had all along). An image is the one kind whose *content* has no textual substitute, so it
/// is the one that travels as a real part of the request.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttachmentKind {
    Image,
}

/// One declared attachment: where it is, how big, and the digest the sender computed.
///
/// Everything here is a *claim* until the loop reads the file: the path is checked against
/// the workspace, the bytes are digested again, and the format is decided from the bytes.
/// A claim that does not match what is on disk is refused by name — never sent as if it were
/// what the sender meant.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnAttachment {
    pub kind: AttachmentKind,
    /// Workspace-relative, forward slashes, no `..`, no drive/UNC prefix.
    pub path: String,
    pub bytes: u64,
    /// `sha256:<hex>` of the staged file, when the sender computed one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
}

/// The most images one turn may carry.
///
/// A request is billed and measured as a whole, and every image is a real payload; a turn
/// that names more than this is refused at submission time with the limit named, instead of
/// becoming an unbounded upload.
pub const MAX_IMAGES_PER_TURN: usize = 8;

/// The most bytes one image may have. The product's own staging budget for one image is the
/// same number, so a file that made it through staging is never refused here for size.
pub const MAX_ATTACHMENT_BYTES: u64 = 10 * 1024 * 1024;

/// What the declared image allowance costs, per image, in the prompt estimate.
///
/// Images are not text: their token cost is a property of the provider's image tokenizer,
/// which no provider in this harness declares. This is an explicit, labelled *estimate*
/// (recorded as such), not a claim about the model — and the reactive overflow recovery in
/// this crate is what covers it being wrong in either direction.
pub const IMAGE_TOKEN_ESTIMATE: u64 = 1_600;

/// One image attachment, as the turn finally treated it.
///
/// The record exists so "the model was told, and this is what it was told" is a machine-
/// readable fact instead of a story: which file, which bytes, which mime, whether it went on
/// the wire, and — when it did not — why not.
///
/// `mime`, `bytes` and `sha256` describe the bytes that would travel, which for a picture
/// inside every budget are the file's own. `reencode` is the other half of that fact: it is
/// present exactly when the copy is not the file, and it carries the file's own type, size,
/// digest and pixel dimensions beside the copy's.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImageReport {
    pub source: String,
    pub mime: String,
    pub bytes: u64,
    pub sha256: String,
    pub sent: bool,
    pub reason: String,
    /// Absent when nothing was re-encoded, so a turn whose pictures all fit produces the same
    /// record it produced before this field existed.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reencode: Option<pet_kernel::ports::ImageReencode>,
}

// ---------------------------------------------------------------------------
// Image attachments (D4.5-A9)
// ---------------------------------------------------------------------------

/// One declared image, after the workspace was actually read.
#[derive(Clone, Debug)]
pub(super) enum LoadedImage {
    /// The bytes on disk are the claimed file and are a format we can name.
    ///
    /// `reencode` is the record of what the copy is when the file's own bytes could not
    /// travel as they were: an image part that is smaller than the file is a *different*
    /// picture, and both the model and the turn's record have to be able to see that.
    Ready {
        part: pet_kernel::ports::ImagePart,
        reencode: Option<pet_kernel::ports::ImageReencode>,
    },
    /// The claim did not survive the check. `source` and `reason` go into the prompt's
    /// placeholder and into the turn's record: an image that cannot be sent is *stated*,
    /// never dropped.
    Refused { source: String, reason: String },
}

impl LoadedImage {
    pub(super) fn part(&self) -> Option<&pet_kernel::ports::ImagePart> {
        match self {
            LoadedImage::Ready { part, .. } => Some(part),
            LoadedImage::Refused { .. } => None,
        }
    }

    pub(super) fn reencode(&self) -> Option<&pet_kernel::ports::ImageReencode> {
        match self {
            LoadedImage::Ready { reencode, .. } => reencode.as_ref(),
            LoadedImage::Refused { .. } => None,
        }
    }

    /// Test-only since W70: the turn's attachment count used to be a narrative fact, and
    /// with that sentence gone the only reader left is the submission test below.
    #[cfg(test)]
    pub(super) fn is_ready(&self) -> bool {
        matches!(self, LoadedImage::Ready { .. })
    }
}

/// The sentence the model is given in place of an image it will not receive — and about the
/// one it will, when that image is not the file the user sent.
///
/// Three distinct facts, because the model and the operator need different reactions: the
/// model cannot take images at all, nobody declared whether it can, or the file itself did
/// not survive the check. Each one names the workspace path, so the model can read the file
/// with a tool instead of pretending it saw the picture.
///
/// The fourth fact is the one that only exists when a picture was scaled: the model is looking
/// at a copy, at a different size from the file, and a model that reads a coordinate off it
/// without knowing that is wrong by the scale factor. So the copy is *stated*, even though
/// nothing was dropped.
pub(super) fn image_placeholder(
    images: &[LoadedImage],
    image_input: CapabilityState,
) -> Option<String> {
    if images.is_empty() {
        return None;
    }
    let mut lines: Vec<String> = Vec::new();
    if !image_input.is_supported() {
        let headline = match image_input {
            CapabilityState::Supported => unreachable!("handled above"),
            CapabilityState::Unsupported => {
                "[image not sent: the model does not support image input]"
            }
            CapabilityState::Unknown => {
                "[image not sent: the model's image input support is undeclared]"
            }
        };
        lines.push(format!(
            "{headline} {} image attachment(s) were not transmitted. Do not claim to have seen them; read the file with a tool if the task needs their content.",
            images.len()
        ));
    }
    let refused: Vec<&LoadedImage> = images
        .iter()
        .filter(|image| matches!(image, LoadedImage::Refused { .. }))
        .collect();
    if !refused.is_empty() {
        lines.push(format!(
            "[image not sent: {} attachment(s) could not be read as an image] Do not claim to have seen them.",
            refused.len()
        ));
    }
    let scaled: Vec<&LoadedImage> = images
        .iter()
        .filter(|image| image.reencode().is_some())
        .collect();
    if !scaled.is_empty() {
        lines.push(format!(
            "[image re-encoded: {} attachment(s) were too large to send as they are, so what you received is a smaller re-encode, not the original file — pixel positions you read off them are on the smaller grid]",
            scaled.len()
        ));
    }
    if lines.is_empty() {
        return None;
    }
    for image in images {
        match image {
            LoadedImage::Ready { part, reencode } => {
                let mut line = format!("- {} ({} bytes, {})", part.source, part.bytes, part.mime);
                if let Some(record) = reencode {
                    line.push_str(&format!(
                        ": a copy of the {} original, {}×{} → {}×{}",
                        record.source_mime,
                        record.source_width,
                        record.source_height,
                        record.sent_width,
                        record.sent_height
                    ));
                    if let Some(quality) = record.jpeg_quality {
                        line.push_str(&format!(" at JPEG quality {quality}"));
                    }
                    if record.alpha_flattened {
                        line.push_str(", transparency flattened onto white");
                    }
                }
                lines.push(line);
            }
            LoadedImage::Refused { source, reason } => lines.push(format!("- {source}: {reason}")),
        }
    }
    Some(lines.join(
        "
",
    ))
}

/// One media fact as a real image part, when the bytes can travel.
///
/// The digest recorded on the part is the **wire** digest (`wireSha256`), not the file's:
/// an image part whose `sha256` described a file the endpoint never received would be an
/// audit trail that disagrees with the bytes. A fact with no wire digest is not turned
/// into a part at all.
pub(super) fn media_part(fact: &ToolMediaFact) -> Option<ImagePart> {
    if fact.vision_basis != VISION_BASIS_NATIVE || fact.kind != "image" {
        return None;
    }
    let data_base64 = fact.data_base64.clone()?;
    let wire_sha256 = fact.wire_sha256.clone()?;
    Some(ImagePart {
        mime: fact.mime.clone(),
        sha256: wire_sha256,
        source: fact.source.clone(),
        bytes: fact.wire_bytes.unwrap_or(fact.bytes),
        data_base64,
    })
}

/// What the model is told about pictures a tool read and it will not receive.
///
/// Its own sentence, because it is its own fact: the attachment sentence is about files the
/// user sent, and folding the two together would tell the model either that the user sent a
/// picture it did not, or that a tool's read was an attachment. Every line names the file
/// and the digest, so a reader can tell "read but not transmitted" from "never read".
///
/// A picture that had to be scaled says so on its own line, because the copy the model would
/// have received is not the file that is still on disk: the file is unchanged, and the copy
/// is a re-encode.
pub(super) fn read_media_placeholder(
    media: &[ToolMediaFact],
    image_input: CapabilityState,
) -> String {
    let why = match image_input {
        CapabilityState::Supported => "this request carried no image parts",
        CapabilityState::Unsupported => "the model does not support image input",
        CapabilityState::Unknown => "the model's image input support is undeclared",
    };
    let mut lines = vec![format!(
        "[image not sent: {why}] {} image(s) a tool read during this turn were not transmitted. Do not claim to have seen them; the files are in the workspace and their bytes are unchanged:",
        media.len()
    )];
    for fact in media {
        let mut line = format!(
            "- {} ({}, {} byte(s), sha256 {})",
            fact.source, fact.mime, fact.bytes, fact.sha256
        );
        if let Some(record) = fact.reencode.as_ref() {
            line.push_str(&format!(
                "; the copy that would have been sent was a re-encode of the {} original, {}×{} → {}×{}",
                record.source_mime,
                record.source_width,
                record.source_height,
                record.sent_width,
                record.sent_height
            ));
            if let Some(quality) = record.jpeg_quality {
                line.push_str(&format!(" at JPEG quality {quality}"));
            }
        }
        lines.push(line);
    }
    lines.join(
        "
",
    )
}

/// What one request will carry from the turn's image attachments.
#[derive(Clone, Debug, Default)]
pub(super) struct RequestImages {
    /// The images the wire will carry.
    pub(super) parts: Vec<ImagePart>,
    /// What the model is told instead, when something was not sent.
    pub(super) placeholder: Option<String>,
    /// The labelled estimate the prompt is charged for the parts above.
    pub(super) tokens: u64,
}

/// Reads one declared image off the workspace and proves it is what it claims to be.
///
/// Every failure is a named refusal instead of a smaller request: the file is missing, the
/// size is not what was declared, the digest is not what was declared, or the bytes are not
/// an image this harness can name. `reason` is what the model reads and what the operator
/// sees in the turn's record.
pub(super) fn load_image(root: &std::path::Path, attachment: &TurnAttachment) -> LoadedImage {
    let source = attachment.path.clone();
    let refuse = |reason: String| LoadedImage::Refused {
        source: source.clone(),
        reason,
    };
    let path = match workspace_file(root, &attachment.path) {
        Ok(path) => path,
        Err(reason) => return refuse(reason),
    };
    let metadata = match std::fs::metadata(&path) {
        Ok(metadata) => metadata,
        Err(error) => {
            return refuse(format!(
                "the file could not be read ({}); it was not sent",
                error.kind()
            ))
        }
    };
    if metadata.len() > MAX_ATTACHMENT_BYTES {
        return refuse(format!(
            "the file is {} bytes, over the {} byte per-image limit; it was not sent",
            metadata.len(),
            MAX_ATTACHMENT_BYTES
        ));
    }
    if metadata.len() != attachment.bytes {
        return refuse(format!(
            "the file is {} bytes but the submission declared {}; it was not sent",
            metadata.len(),
            attachment.bytes
        ));
    }
    let bytes = match std::fs::read(&path) {
        Ok(bytes) => bytes,
        Err(error) => {
            return refuse(format!(
                "the file could not be read ({}); it was not sent",
                error.kind()
            ))
        }
    };
    let digest = sha256_digest(&bytes);
    if let Some(declared) = attachment.sha256.as_ref() {
        if declared != &digest {
            return refuse(format!(
                "the file's bytes are {digest} but the submission declared {declared}; it was not sent"
            ));
        }
    }
    // The same three budgets `fs.read` applies, from the same function: a submitted
    // screenshot and a read screenshot reach the same endpoint, so a rule enforced on only
    // one of them is not a rule (W21 / audit 3-06). A 4K screenshot is under the byte limit
    // and past what an endpoint accepts, so it is scaled here exactly as it would be there.
    let sent = match pet_kernel::media::scale_image(&bytes) {
        Ok(sent) => sent,
        Err(refusal) => {
            return refuse(format!(
                "{}; it was not sent",
                refusal.reason(bytes.len() as u64)
            ))
        }
    };
    let reencode = sent.reencode_record(bytes.len() as u64, &digest);
    LoadedImage::Ready {
        part: ImagePart {
            mime: sent.mime.to_string(),
            sha256: sha256_digest(&sent.bytes),
            source,
            bytes: sent.bytes.len() as u64,
            data_base64: pet_kernel::base64::encode(&sent.bytes),
        },
        reencode,
    }
}

/// Resolves one workspace-relative attachment path, refusing every escape.
///
/// The three refusals are the whole point: an absolute path, any `..` component (which is how
/// a relative path climbs out), and a path whose real target resolves outside the workspace
/// (a junction or symlink). The comparison is on canonical paths, so a symlinked directory
/// cannot smuggle a file in from elsewhere.
fn workspace_file(root: &std::path::Path, relative: &str) -> Result<std::path::PathBuf, String> {
    use std::path::Component;
    if relative.trim().is_empty() {
        return Err("the attachment names no path; it was not sent".to_string());
    }
    let candidate = std::path::Path::new(relative);
    if candidate.is_absolute() || candidate.has_root() {
        return Err(format!(
            "{relative} is an absolute path; attachments must be workspace-relative"
        ));
    }
    for component in candidate.components() {
        match component {
            Component::Normal(_) | Component::CurDir => {}
            Component::ParentDir => {
                return Err(format!(
                    "{relative} climbs out of the workspace with `..`; it was not sent"
                ))
            }
            _ => {
                return Err(format!(
                    "{relative} is not a plain workspace-relative path; it was not sent"
                ))
            }
        }
    }
    let root = root.canonicalize().map_err(|error| {
        format!(
            "the workspace is not readable ({}); nothing was sent",
            error.kind()
        )
    })?;
    let joined = root.join(candidate);
    let resolved = joined.canonicalize().map_err(|error| {
        format!(
            "{relative} cannot be resolved ({}); it was not sent",
            error.kind()
        )
    })?;
    if !resolved.starts_with(&root) {
        return Err(format!(
            "{relative} resolves outside the workspace; it was not sent"
        ));
    }
    Ok(resolved)
}

/// Appends the placeholder to the message that carries this turn's ask.
///
/// The ask is the last user message. When the assembled history holds none (a turn whose
/// only records are system-level), the placeholder becomes its own system message rather
/// than being lost: the one thing that must never happen is the model being handed a task
/// about a picture with nothing said about the picture.
pub(super) fn append_placeholder(messages: &mut Vec<ChatMessage>, placeholder: &str) {
    if let Some(message) = messages
        .iter_mut()
        .rev()
        .find(|message| message.role == pet_kernel::ports::Role::User)
    {
        if !message.text.is_empty() {
            message.text.push_str(
                "

",
            );
        }
        message.text.push_str(placeholder);
        return;
    }
    messages.push(ChatMessage::new(
        pet_kernel::ports::Role::System,
        placeholder.to_string(),
    ));
}

/// Attaches the loaded images to the message that carries this turn's ask.
///
/// `ask` is the submission's own text: the message it came from is the one the images belong
/// to, which keeps provenance (the picture arrived with *that* request) even when earlier
/// history has been folded. A history whose ask is not in the window any more falls back to
/// the last user message, which is still this turn's ask in every shape the loop produces.
pub(super) fn attach_images(
    messages: &mut Vec<ChatMessage>,
    ask: &str,
    images: &[pet_kernel::ports::ImagePart],
) {
    if images.is_empty() {
        return;
    }
    let exact = messages
        .iter()
        .rposition(|message| message.role == pet_kernel::ports::Role::User && message.text == ask);
    let target = exact.or_else(|| {
        messages
            .iter()
            .rposition(|message| message.role == pet_kernel::ports::Role::User)
    });
    if let Some(index) = target {
        let mut parts = std::mem::take(&mut messages[index].images);
        parts.extend(images.iter().cloned());
        messages[index].images = parts;
        return;
    }
    // No user message at all: the images have nowhere to ride, so they are described
    // instead of sent. Reaching here means the assembled history is not a conversation this
    // loop produced, and saying so is better than a request that silently lost them.
    let placeholder = format!(
        "[image not sent: no user message carried this turn's request] {} image(s) were not transmitted ({})",
        images.len(),
        images
            .iter()
            .map(|part| part.source.clone())
            .collect::<Vec<_>>()
            .join(", ")
    );
    append_placeholder(messages, &placeholder);
}
