use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{
    CapabilityState, ChatMessage, ImagePart, ToolMediaFact, VISION_BASIS_NATIVE,
};
use serde::{Deserialize, Serialize};

pub use pet_kernel::event::{AttachmentKind, TurnAttachment};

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
/// Re-exported from `pet-context` so the assembler, admission and this crate price an image
/// with one number.
pub use pet_context::IMAGE_TOKEN_ESTIMATE;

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

/// Whether an attachment traveled on this request, traveled earlier in the turn, or never did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum ImagePresence {
    /// The image part rides this request.
    SentNow,
    /// The image part was carried by an earlier request of this turn and is not resent here.
    SentEarlier,
    /// The image part has not traveled in this turn. `window_refused` says whether this
    /// request refused it for room, so the sentence can name the reason.
    NeverSent { window_refused: bool },
}

/// The sentence the model is given in place of an image it will not receive — and about the
/// one it will, when that image is not the file the user sent.
///
/// Three distinct facts, because the model and the operator need different reactions: the
/// model cannot take images at all, nobody declared whether it can, or the file itself did
/// not survive the check. Each one names the workspace path, so the model can read the file
/// with a tool instead of pretending it saw the picture.
///
/// The fourth fact is the one that only exists when a picture was scaled *and actually sent*:
/// the model is looking at a copy, at a different size from the file, and a model that reads a
/// coordinate off it without knowing that is wrong by the scale factor. Earlier-turn sends are
/// stated as history ("sent earlier"), never as something this request just delivered.
pub(super) fn image_placeholder(
    images: &[LoadedImage],
    image_input: CapabilityState,
    presence: &[ImagePresence],
) -> Option<String> {
    if images.is_empty() {
        return None;
    }
    debug_assert_eq!(
        images.len(),
        presence.len(),
        "every image has one sending disposition"
    );
    let presence_at = |index: usize| {
        presence
            .get(index)
            .copied()
            .unwrap_or(ImagePresence::NeverSent {
                window_refused: false,
            })
    };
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
    let sent_now_scaled = images
        .iter()
        .enumerate()
        .filter(|(index, image)| {
            matches!(presence_at(*index), ImagePresence::SentNow) && image.reencode().is_some()
        })
        .count();
    if sent_now_scaled > 0 {
        lines.push(format!(
            "[image re-encoded: {sent_now_scaled} attachment(s) were too large to send as they are, so what you received is a smaller re-encode, not the original file — pixel positions you read off them are on the smaller grid]"
        ));
    }
    let sent_earlier = images
        .iter()
        .enumerate()
        .filter(|(index, image)| {
            matches!(presence_at(*index), ImagePresence::SentEarlier)
                && matches!(image, LoadedImage::Ready { .. })
        })
        .count();
    if sent_earlier > 0 {
        lines.push(format!(
            "[image not resent in this request: {sent_earlier} attachment(s) were sent earlier in this turn and are not attached to this request; you already received them earlier in the turn]"
        ));
    }
    if image_input.is_supported() {
        let window_refused: Vec<&str> = images
            .iter()
            .enumerate()
            .filter(|(index, image)| {
                matches!(image, LoadedImage::Ready { .. })
                    && matches!(
                        presence_at(*index),
                        ImagePresence::NeverSent {
                            window_refused: true
                        }
                    )
            })
            .filter_map(|(_, image)| match image {
                LoadedImage::Ready { part, .. } => Some(part.source.as_str()),
                LoadedImage::Refused { .. } => None,
            })
            .collect();
        if !window_refused.is_empty() {
            lines.push(format!(
                "[image not sent: {} image attachment(s) would not fit the model's declared context window] Do not claim to have seen them; the files are in the workspace and a tool can read them: {}",
                window_refused.len(),
                window_refused.join(", ")
            ));
        }
        let never_sent: Vec<&str> = images
            .iter()
            .enumerate()
            .filter(|(index, image)| {
                matches!(image, LoadedImage::Ready { .. })
                    && matches!(
                        presence_at(*index),
                        ImagePresence::NeverSent {
                            window_refused: false
                        }
                    )
            })
            .filter_map(|(_, image)| match image {
                LoadedImage::Ready { part, .. } => Some(part.source.as_str()),
                LoadedImage::Refused { .. } => None,
            })
            .collect();
        if !never_sent.is_empty() {
            lines.push(format!(
                "[image not sent: {} attachment(s) were not transmitted] Do not claim to have seen them; the files are in the workspace and a tool can read them: {}",
                never_sent.len(),
                never_sent.join(", ")
            ));
        }
    }
    if lines.is_empty() {
        return None;
    }
    for (index, image) in images.iter().enumerate() {
        match image {
            LoadedImage::Ready { part, reencode } => {
                let mut line = format!("- {} ({} bytes, {})", part.source, part.bytes, part.mime);
                if let Some(record) = reencode {
                    if matches!(presence_at(index), ImagePresence::SentEarlier) {
                        line.push_str(&format!(
                            ": sent earlier as a copy of the {} original, {}×{} → {}×{}, so pixel positions read off it are on the smaller grid",
                            record.source_mime,
                            record.source_width,
                            record.source_height,
                            record.sent_width,
                            record.sent_height
                        ));
                    } else {
                        line.push_str(&format!(
                            ": a copy of the {} original, {}×{} → {}×{}",
                            record.source_mime,
                            record.source_width,
                            record.source_height,
                            record.sent_width,
                            record.sent_height
                        ));
                    }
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

/// One tool-read media fact with the operation that produced it.
///
/// The operation id is carried beside the fact, not inside it: `ToolMediaFact` is the
/// durable record of what a tool read, and this wrapper is the turn's own attribution for
/// the request that will carry it. There is still one media account; this is a label on
/// each entry, not a second list of facts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct ReadMediaFact {
    pub(super) operation_id: String,
    pub(super) fact: ToolMediaFact,
    /// The turn round whose tool response returned this media; projection emits one image
    /// message per round, so admission prices each round as its own message.
    pub(super) round: u64,
}

/// One tool-read image that will travel, with the operation that read it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct ToolImage {
    pub(super) operation_id: String,
    pub(super) part: ImagePart,
}

/// The identity of one tool-read image on the sending ledger: the operation that produced it,
/// the path it came from and the wire digest of the picture that travels.
///
/// An operation id alone is not an image identity: one tool operation can report several
/// media facts, and only some of them can travel. The source distinguishes two files read by
/// the same operation; the digest distinguishes a changed file under the same path.
pub(super) fn tool_media_key(operation_id: &str, part: &ImagePart) -> String {
    format!("{operation_id}\0{}\0{}", part.source, part.sha256)
}

/// The same identity over a durable media fact, when it can travel as an image part.
pub(super) fn tool_media_fact_key(operation_id: &str, fact: &ToolMediaFact) -> Option<String> {
    if fact.vision_basis != VISION_BASIS_NATIVE || fact.kind != "image" {
        return None;
    }
    let wire_sha256 = fact.wire_sha256.as_deref()?;
    Some(format!("{operation_id}\0{}\0{wire_sha256}", fact.source))
}

/// The identity of a read-media fact, when the fact can be turned into a traveling part.
pub(super) fn read_media_key(media: &ReadMediaFact) -> Option<String> {
    media_part(&media.fact).map(|part| tool_media_key(&media.operation_id, &part))
}

/// The durable proof that one media identity was admitted into a projection **and delivered**
/// by a usable provider reply.
///
/// The proof is content-addressed and names the operation, source, wire digest and length, so
/// its presence is evidence of delivery and attribution rather than a property of whatever
/// bytes happen to live under the media digest. It is written only after the provider answers
/// the carrying request with a usable reply; a refused, cancelled or terminated request and a
/// window-refused picture never get one, and old records without one cannot be replayed merely
/// because the media bytes exist.
#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
struct MediaAdmissionProof<'a> {
    version: &'static str,
    operation_id: &'a str,
    source: &'a str,
    mime: &'a str,
    sha256: &'a str,
    bytes: u64,
}

const MEDIA_ADMISSION_PROOF_VERSION: &str = "pet-loop/media-admission/v1";

pub(super) fn media_admission_proof(
    operation_id: &str,
    source: &str,
    mime: &str,
    sha256: &str,
    bytes: u64,
) -> Option<(String, Vec<u8>)> {
    let proof = MediaAdmissionProof {
        version: MEDIA_ADMISSION_PROOF_VERSION,
        operation_id,
        source,
        mime,
        sha256,
        bytes,
    };
    let bytes = serde_json::to_vec(&proof).ok()?;
    let digest = sha256_digest(&bytes);
    Some((digest, bytes))
}

pub(super) fn media_admission_proof_for_fact(
    operation_id: &str,
    fact: &ToolMediaFact,
) -> Option<(String, Vec<u8>)> {
    let wire_sha256 = fact.wire_sha256.as_deref()?;
    media_admission_proof(
        operation_id,
        &fact.source,
        &fact.mime,
        wire_sha256,
        fact.wire_bytes.unwrap_or(fact.bytes),
    )
}

/// The user message a tool-read image set renders as, used to price admission against the
/// exact bytes `pet-context` projects into the history.
///
/// The assembled history places the picture message after the tool round that returned it;
/// when no picture can travel, `notice` is the message's only text, so an unsent picture is
/// still stated rather than lost.
pub(super) fn tool_media_tail(images: &[ToolImage], notice: Option<&str>) -> Option<ChatMessage> {
    if images.is_empty() {
        return notice
            .map(|text| ChatMessage::new(pet_kernel::ports::Role::User, text.to_string()));
    }
    let ordered: Vec<(String, ImagePart)> = images
        .iter()
        .map(|image| (image.operation_id.clone(), image.part.clone()))
        .collect();
    let mut message = pet_context::tool_media_message(&ordered);
    if let Some(notice) = notice {
        message.text.push_str("\n\n");
        message.text.push_str(notice);
    }
    Some(message)
}

/// Tokens the trailing tool-media message adds to a request: its attribution text, envelope
/// and the labelled estimate for each image part it carries, all from the assembler's own
/// estimator. One entry for admission and sending alike.
pub(super) fn tool_media_tokens(images: &[ToolImage], notice: Option<&str>) -> u64 {
    match tool_media_tail(images, notice) {
        Some(tail) => pet_context::message_tokens(std::slice::from_ref(&tail)),
        None => 0,
    }
}

/// What the model is told about pictures a tool read and this request does not carry.
///
/// Its own sentence, because it is its own fact: the attachment sentence is about files the
/// user sent, and folding the two together would tell the model either that the user sent a
/// picture it did not, or that a tool's read was an attachment. Every line names the file
/// and the digest, so a reader can tell "read but not transmitted" from "never read".
///
/// `sent_earlier` names the operations whose pictures already traveled on an earlier request
/// of this turn. Those are stated as not resent in *this* request — never as never delivered.
///
/// A picture that had to be scaled says so on its own line, because the copy the model would
/// have received is not the file that is still on disk: the file is unchanged, and the copy
/// is a re-encode.
pub(super) fn read_media_placeholder(
    media: &[ReadMediaFact],
    image_input: CapabilityState,
    sent_earlier: &std::collections::HashSet<String>,
    window_refused: bool,
) -> String {
    let mut never_sent: Vec<(&ReadMediaFact, String)> = Vec::new();
    let mut already_sent: Vec<&ReadMediaFact> = Vec::new();
    for media in media {
        if read_media_key(media).is_some_and(|key| sent_earlier.contains(&key)) {
            already_sent.push(media);
        } else {
            never_sent.push((
                media,
                media_unsent_reason(media, image_input, window_refused),
            ));
        }
    }
    let mut lines: Vec<String> = Vec::new();
    if !never_sent.is_empty() {
        let capability_why = match image_input {
            CapabilityState::Supported => None,
            CapabilityState::Unsupported => Some("the model does not support image input"),
            CapabilityState::Unknown => Some("the model's image input support is undeclared"),
        };
        let all_window_refused = capability_why.is_none()
            && never_sent.iter().all(|(media, why)| {
                media_part(&media.fact).is_some() && why == MEDIA_WINDOW_REFUSED
            });
        let headline = match capability_why {
            Some(why) => format!("[image not sent: {why}]"),
            None if all_window_refused => {
                "[image not sent: would not fit the model's declared context window]".to_string()
            }
            None => "[image not sent: the image could not be carried in this request]".to_string(),
        };
        if all_window_refused {
            lines.push(format!(
                "{headline} {} image(s) a tool read during this turn would not fit the model's declared context window and were not transmitted. Do not claim to have seen them; the files are in the workspace and their bytes are unchanged:",
                never_sent.len()
            ));
        } else {
            lines.push(format!(
                "{headline} {} image(s) a tool read during this turn were not transmitted. Do not claim to have seen them; the files are in the workspace and their bytes are unchanged:",
                never_sent.len()
            ));
        }
        for (media, why) in &never_sent {
            lines.push(media_placeholder_line(
                media,
                MediaPlaceholderStatus::NeverSent(why),
            ));
        }
    }
    if !already_sent.is_empty() {
        lines.push(format!(
            "[image not resent in this request: {} image(s) a tool read during this turn were sent earlier and are not attached to this request; you already received them earlier in the turn, so do not treat them as never delivered. The files are in the workspace and their bytes are unchanged:",
            already_sent.len()
        ));
        for media in &already_sent {
            lines.push(media_placeholder_line(
                media,
                MediaPlaceholderStatus::SentEarlier,
            ));
        }
    }
    lines.join(
        "
",
    )
}

const MEDIA_WINDOW_REFUSED: &str = "would not fit the model's declared context window";

fn media_unsent_reason(
    media: &ReadMediaFact,
    image_input: CapabilityState,
    window_refused: bool,
) -> String {
    match image_input {
        CapabilityState::Unsupported => "the model does not support image input".to_string(),
        CapabilityState::Unknown => "the model's image input support is undeclared".to_string(),
        CapabilityState::Supported => {
            if window_refused && media_part(&media.fact).is_some() {
                MEDIA_WINDOW_REFUSED.to_string()
            } else {
                "the image could not be carried in this request".to_string()
            }
        }
    }
}

enum MediaPlaceholderStatus<'a> {
    SentEarlier,
    NeverSent(&'a str),
}

fn media_placeholder_line(media: &ReadMediaFact, status: MediaPlaceholderStatus<'_>) -> String {
    let fact = &media.fact;
    let sent_earlier = matches!(status, MediaPlaceholderStatus::SentEarlier);
    let mut line = format!(
        "- {} (operation {}; {}, {} byte(s), sha256 {})",
        fact.source, media.operation_id, fact.mime, fact.bytes, fact.sha256
    );
    match status {
        MediaPlaceholderStatus::SentEarlier => line.push_str(
            ": not resent in this request — sent earlier in this turn; you already received it earlier in the turn, so do not treat it as never delivered",
        ),
        MediaPlaceholderStatus::NeverSent(why) => {
            line.push_str(&format!(": not sent — {why}; do not claim to have seen it"));
        }
    }
    if let Some(record) = fact.reencode.as_ref() {
        if sent_earlier {
            line.push_str(&format!(
                "; the copy received earlier was a re-encode of the {} original, {}×{} → {}×{}, so pixel positions read off it are on the smaller grid",
                record.source_mime,
                record.source_width,
                record.source_height,
                record.sent_width,
                record.sent_height
            ));
        } else {
            line.push_str(&format!(
                "; the copy that would have been sent was a re-encode of the {} original, {}×{} → {}×{}",
                record.source_mime,
                record.source_width,
                record.source_height,
                record.sent_width,
                record.sent_height
            ));
        }
        if let Some(quality) = record.jpeg_quality {
            line.push_str(&format!(" at JPEG quality {quality}"));
        }
    }
    line
}

/// What one request will carry from the turn's images.
#[derive(Clone, Debug, Default)]
pub(super) struct RequestImages {
    /// The original submission attachments that ride the user message that asked for them.
    pub(super) attachment_parts: Vec<ImagePart>,
    /// Tool-read media identities newly projected into the assembled history by this
    /// request; they enter the sending ledger only after a usable provider reply.
    pub(super) pending_tool_media: Vec<String>,
    /// What the model is told instead of original attachments that were not sent.
    pub(super) placeholder: Option<String>,
    /// What the model is told instead of tool-read media that was not sent.
    pub(super) tool_placeholder: Option<String>,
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

/// The attribution a trailing note carries when this turn's ask is not present verbatim.
const TURN_REQUEST_NOTE_HEADER: &str =
    "[harness note about this turn's request — the request message \
itself is not present verbatim in the assembled history]";

/// The attribution a standalone attachment message carries when this turn's ask is not present
/// verbatim in the assembled history.
const TURN_REQUEST_ATTACHMENT_HEADER: &str = "[image attachment(s) for this turn's request — the \
request message itself is not present verbatim in the assembled history]";

/// Appends the placeholder to the message that carries this turn's ask.
///
/// The message is identified by the index of the turn's own `user_intent` record in the
/// assembled request (`ask_index`), never by searching the list for matching text: a later
/// child-result, live-background or steering message can repeat the same words, and appending
/// to it would rewrite bytes that belong to another block. When the indexed message is not a
/// user message carrying the exact ask verbatim, the placeholder rides its own attributed user
/// message; there is no fallback to an arbitrary last user message.
pub(super) fn append_placeholder(
    messages: &mut Vec<ChatMessage>,
    ask_index: Option<usize>,
    ask: &str,
    placeholder: &str,
) {
    if let Some(index) = indexed_ask_message(messages, ask_index, ask) {
        let message = &mut messages[index];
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
        pet_kernel::ports::Role::User,
        format!("{TURN_REQUEST_NOTE_HEADER}\n{placeholder}"),
    ));
}

/// Attaches the submission's original attachment images to the message that carries this
/// turn's ask.
///
/// The target is the indexed `user_intent` message, not a text search over the whole list: a
/// trailing same-text child/steering block is never chosen over the real ask. When the ask is
/// not present verbatim in the assembled history (folded away, truncated or projected), the
/// images travel on their own attributed user message rather than being appended to the last
/// `Role::User` message.
/// Pictures a tool read never come through here: they are projected into the history at the
/// tool round that returned them so this message stays the unchanged cached prefix.
pub(super) fn attach_images(
    messages: &mut Vec<ChatMessage>,
    ask_index: Option<usize>,
    ask: &str,
    images: &[pet_kernel::ports::ImagePart],
) {
    if images.is_empty() {
        return;
    }
    if let Some(index) = indexed_ask_message(messages, ask_index, ask) {
        let mut parts = std::mem::take(&mut messages[index].images);
        parts.extend(images.iter().cloned());
        messages[index].images = parts;
        return;
    }
    messages.push(
        ChatMessage::new(
            pet_kernel::ports::Role::User,
            TURN_REQUEST_ATTACHMENT_HEADER.to_string(),
        )
        .with_images(images.to_vec()),
    );
}

fn indexed_ask_message(
    messages: &[ChatMessage],
    ask_index: Option<usize>,
    ask: &str,
) -> Option<usize> {
    let index = ask_index?;
    let message = messages.get(index)?;
    (message.role == pet_kernel::ports::Role::User && message.text == ask).then_some(index)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::{ChatMessage, ImagePart, Role};

    fn image(source: &str) -> ImagePart {
        ImagePart {
            mime: "image/png".to_string(),
            sha256: "sha256:test".to_string(),
            source: source.to_string(),
            bytes: 1,
            data_base64: "AA==".to_string(),
        }
    }

    #[test]
    fn attach_images_uses_only_the_exact_ask_and_never_the_live_or_child_tail() {
        let mut messages = vec![
            ChatMessage::new(Role::User, "the real ask"),
            ChatMessage::new(
                Role::User,
                "[live context: background state, not a new user request] live bytes",
            ),
        ];
        let tail_before = messages[1].clone();
        attach_images(&mut messages, Some(0), "the real ask", &[image("ask.png")]);
        assert_eq!(messages[0].images.len(), 1);
        assert_eq!(messages[1], tail_before, "the live/child tail is untouched");
        assert_eq!(messages.len(), 2);
    }

    #[test]
    fn attach_images_without_exact_ask_adds_an_attributed_user_message() {
        let mut messages = vec![
            ChatMessage::new(
                Role::User,
                "[live context: background state, not a new user request] live bytes",
            ),
            ChatMessage::new(Role::User, "CHILD-RESULT"),
        ];
        let before = messages.clone();
        attach_images(
            &mut messages,
            None,
            "the ask that is not present verbatim",
            &[image("ask.png")],
        );
        assert_eq!(
            &messages[..before.len()],
            &before[..],
            "the live/child tails keep their bytes"
        );
        let carry = messages.last().expect("the attributed message");
        assert_eq!(carry.role, Role::User);
        assert_eq!(carry.images.len(), 1);
        assert!(
            carry.text.contains("this turn's request"),
            "the message states whose attachment it is: {}",
            carry.text
        );
        assert!(!carry.text.contains("live context"));
        assert!(!carry.text.contains("CHILD-RESULT"));
    }

    #[test]
    fn placeholder_appends_to_exact_ask_only() {
        let mut messages = vec![
            ChatMessage::new(Role::User, "the real ask"),
            ChatMessage::new(
                Role::User,
                "[live context: background state, not a new user request] live bytes",
            ),
        ];
        let tail_before = messages[1].clone();
        append_placeholder(
            &mut messages,
            Some(0),
            "the real ask",
            "[image not sent: test]",
        );
        assert!(messages[0].text.contains("[image not sent: test]"));
        assert_eq!(messages[1], tail_before, "the live/child tail is untouched");
        assert_eq!(messages.len(), 2);
    }

    #[test]
    fn placeholder_without_exact_ask_adds_an_attributed_user_message() {
        let mut messages = vec![ChatMessage::new(Role::User, "CHILD-RESULT")];
        let before = messages[0].clone();
        append_placeholder(&mut messages, None, "missing ask", "[image not sent: test]");
        assert_eq!(messages[0], before, "the child tail is untouched");
        let note = messages.last().expect("the attributed note");
        assert_eq!(note.role, Role::User);
        assert!(note.text.contains("[image not sent: test]"));
        assert!(
            note.text.contains("this turn's request"),
            "the note states whose request it belongs to: {}",
            note.text
        );
    }

    #[test]
    fn same_text_steering_tail_is_never_chosen_over_the_indexed_intent() {
        let mut messages = vec![
            ChatMessage::new(Role::User, "same text"),
            ChatMessage::new(Role::Assistant, "answer"),
            ChatMessage::new(Role::User, "same text"),
        ];
        let tail_before = messages[2].clone();
        attach_images(&mut messages, Some(0), "same text", &[image("ask.png")]);
        assert_eq!(messages[0].images.len(), 1);
        assert_eq!(
            messages[2], tail_before,
            "the later same-text user message is untouched"
        );
        append_placeholder(
            &mut messages,
            Some(0),
            "same text",
            "[image not sent: test]",
        );
        assert!(messages[0].text.contains("[image not sent: test]"));
        assert_eq!(messages[2], tail_before);

        let mut without_identity = vec![
            ChatMessage::new(Role::User, "same text"),
            ChatMessage::new(Role::User, "same text"),
        ];
        attach_images(
            &mut without_identity,
            None,
            "same text",
            &[image("ask.png")],
        );
        assert!(
            without_identity[0].images.is_empty() && without_identity[1].images.is_empty(),
            "without an identity no existing user message is guessed"
        );
        let last_index = without_identity.len() - 1;
        assert_eq!(without_identity[last_index].images.len(), 1);
        assert!(without_identity[last_index]
            .text
            .contains("this turn's request"));
    }
}
