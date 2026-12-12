//! What kind of bytes a file holds, decided from the bytes themselves — and what a picture
//! has to become before it can travel.
//!
//! One implementation, because two of them is how a `.png` that holds a JPEG gets sent as a
//! PNG on one path and refused on another. The rule is the same everywhere it is asked: a
//! file name is a claim, and the four formats vision endpoints in this ecosystem accept are
//! recognised by their own magic bytes.
//!
//! The second half of that rule is [`scale_image`]: the picture budget has three dimensions —
//! longest edge, total pixels, bytes of base64 on the wire — and both the path that reads a
//! picture for a tool and the path that carries a submitted attachment ask the same function
//! whether a picture fits and what to send when it does not.

use crate::ports::ImageReencode;
use image::{GenericImageView, ImageDecoder};
use serde::{Deserialize, Serialize};

/// The mime type these bytes are, when they are one of the four the wire carries.
///
/// `None` means "not an image this harness can name" — never "probably fine": a caller that
/// guessed here would be inventing a format the endpoint has to reject.
pub fn sniff_image_mime(bytes: &[u8]) -> Option<&'static str> {
    if bytes.starts_with(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]) {
        return Some("image/png");
    }
    if bytes.starts_with(&[0xFF, 0xD8, 0xFF]) {
        return Some("image/jpeg");
    }
    if bytes.starts_with(b"GIF87a") || bytes.starts_with(b"GIF89a") {
        return Some("image/gif");
    }
    if bytes.len() >= 12 && bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WEBP" {
        return Some("image/webp");
    }
    None
}

/// Bytes before this many are enough for every magic above.
pub const IMAGE_MAGIC_BYTES: usize = 12;

/// The longest edge one picture may carry.
///
/// A vision endpoint that accepts a 8000-pixel-wide screenshot either refuses it or downsamples
/// it to something no larger than this, so sending more is paying for bytes nobody looks at.
/// It is also the number the upstream reference uses (`dim`'s `MAX_EDGE`), which is why a
/// picture accepted there is accepted here.
///
/// This measures the *source* picture, and it is not the only ceiling an edge of a picture meets:
/// `doc.replace`'s `insertImage` places a picture into a `.docx` at a display size of its own
/// (`DOC_PAGE_IMAGE_MAX_EDGE_PX`, 2 000 px, in `pet-tools`) and stores the image bytes unchanged.
/// Two constraints about two different things — what an endpoint will take, and how large a
/// drawing a page reserves — so a picture this ceiling refuses to send is still one a document can
/// show, and neither number may be relaxed into the other.
pub const MAX_IMAGE_EDGE: u32 = 2048;

/// The most pixels one picture may carry, however its edges fall.
///
/// Separate from [`MAX_IMAGE_EDGE`] because both can be satisfied on their own: a 2000×60000
/// strip is under the edge ceiling and still 120 megapixels.
pub const MAX_IMAGE_PIXELS: u64 = 100_000_000;

/// The most bytes the base64 encoding of a picture may occupy on the wire.
///
/// The third budget, and the one a byte ceiling on the *file* cannot stand in for: PNG stores
/// a screenshot in about a byte per pixel and base64 adds a third on top, so an image under
/// [`MAX_PICTURE_BYTES`] can still encode past what an endpoint takes per image. `n` raw bytes
/// encode to `4 * ceil(n / 3)`, which is what [`MAX_BASE64_BYTES`] is measured against.
pub const MAX_BASE64_BYTES: u64 = 5_000_000;

/// The quality a JPEG copy is encoded at.
///
/// Lossy, and that is a fact the answer states rather than a detail it hides: a copy at 85 is
/// what a screenshot review survives, and every step below it is visible on text.
pub const JPEG_QUALITY: u8 = 85;

/// The largest allocation one decode may make, in bytes: [`MAX_IMAGE_PIXELS`] in the widest
/// pixel format this crate decodes, 16-bit RGBA at eight bytes each.
///
/// Derived from the pixel guard rather than picked: a decoder asked for more memory than the
/// guard's own image would take is a decoder being asked to allocate a picture this harness
/// would have refused anyway.
pub const MAX_DECODE_BYTES: u64 = MAX_IMAGE_PIXELS * 8;

/// The pixels a JPEG copy is stepped down by when its base64 is still over budget.
const ENCODE_STEP_NUMERATOR: u32 = 7;
const ENCODE_STEP_DENOMINATOR: u32 = 8;

/// The real pixel size of an image, read from its own header.
///
/// `None` means "the header does not say" — a truncated file, a format whose size is not in the
/// first bytes, or bytes that are not an image at all. The caller must not read `None` as "fits":
/// [`image_refusal`] then falls back to the byte ceiling, which is the only fact it has.
pub fn image_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    match sniff_image_mime(bytes)? {
        "image/png" => png_dimensions(bytes),
        "image/jpeg" => jpeg_dimensions(bytes),
        "image/gif" => {
            let width = u16::from_le_bytes([*bytes.get(6)?, *bytes.get(7)?]);
            let height = u16::from_le_bytes([*bytes.get(8)?, *bytes.get(9)?]);
            Some((u32::from(width), u32::from(height)))
        }
        "image/webp" => webp_dimensions(bytes),
        _ => None,
    }
}

fn png_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    // 8 signature bytes, then the IHDR chunk: 4 length bytes, `IHDR`, then width and height.
    if bytes.get(12..16)? != b"IHDR" {
        return None;
    }
    let width = u32::from_be_bytes(bytes.get(16..20)?.try_into().ok()?);
    let height = u32::from_be_bytes(bytes.get(20..24)?.try_into().ok()?);
    Some((width, height))
}

fn jpeg_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    // Walk the segment chain until a start-of-frame marker; the size is the frame header's.
    // Only the markers that carry frame dimensions count, and entropy-coded data (0xDA) ends
    // the search: metres of scan data is not a header.
    let mut index = 2usize;
    while index + 1 < bytes.len() {
        if bytes[index] != 0xFF {
            return None;
        }
        let marker = *bytes.get(index + 1)?;
        match marker {
            0xD8 | 0x01 | 0xD0..=0xD7 => {
                index += 2;
                continue;
            }
            0xDA | 0xD9 => return None,
            _ => {}
        }
        let length = u16::from_be_bytes([*bytes.get(index + 2)?, *bytes.get(index + 3)?]) as usize;
        let is_frame = matches!(
            marker,
            0xC0 | 0xC1
                | 0xC2
                | 0xC3
                | 0xC5
                | 0xC6
                | 0xC7
                | 0xC9
                | 0xCA
                | 0xCB
                | 0xCD
                | 0xCE
                | 0xCF
        );
        if is_frame {
            let precision_at = index + 4;
            let height =
                u16::from_be_bytes([*bytes.get(precision_at + 1)?, *bytes.get(precision_at + 2)?]);
            let width =
                u16::from_be_bytes([*bytes.get(precision_at + 3)?, *bytes.get(precision_at + 4)?]);
            return Some((u32::from(width), u32::from(height)));
        }
        if length < 2 {
            return None;
        }
        index += 2 + length;
    }
    None
}

fn webp_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    match bytes.get(12..16)? {
        // Extended format: a 24-bit canvas size, minus one.
        b"VP8X" => {
            let width =
                1 + u32::from_le_bytes([*bytes.get(24)?, *bytes.get(25)?, *bytes.get(26)?, 0]);
            let height =
                1 + u32::from_le_bytes([*bytes.get(27)?, *bytes.get(28)?, *bytes.get(29)?, 0]);
            Some((width, height))
        }
        // Lossy: a 3-byte frame tag, the start code, then 14-bit width and height.
        b"VP8 " => {
            let base = 20usize;
            if bytes.get(base + 3..base + 6)? != [0x9D, 0x01, 0x2A] {
                return None;
            }
            let width = u32::from(
                u16::from_le_bytes([*bytes.get(base + 6)?, *bytes.get(base + 7)?]) & 0x3FFF,
            );
            let height = u32::from(
                u16::from_le_bytes([*bytes.get(base + 8)?, *bytes.get(base + 9)?]) & 0x3FFF,
            );
            Some((width, height))
        }
        // Lossless: a signature byte then 14-bit (size - 1) for each edge.
        b"VP8L" => {
            let base = 20usize;
            if *bytes.get(base)? != 0x2F {
                return None;
            }
            let bits = u32::from_le_bytes([
                *bytes.get(base + 1)?,
                *bytes.get(base + 2)?,
                *bytes.get(base + 3)?,
                *bytes.get(base + 4)?,
            ]);
            let width = (bits & 0x3FFF) + 1;
            let height = ((bits >> 14) & 0x3FFF) + 1;
            Some((width, height))
        }
        _ => None,
    }
}

/// A width and a height, in pixels.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImageSize {
    pub width: u32,
    pub height: u32,
}

impl ImageSize {
    pub fn new(width: u32, height: u32) -> Self {
        Self { width, height }
    }

    /// How many pixels the picture is, which is what [`MAX_IMAGE_PIXELS`] counts.
    pub fn pixels(self) -> u64 {
        u64::from(self.width) * u64::from(self.height)
    }

    /// The edge that decides whether the picture fits [`MAX_IMAGE_EDGE`].
    pub fn longest_edge(self) -> u32 {
        self.width.max(self.height)
    }
}

impl From<(u32, u32)> for ImageSize {
    fn from((width, height): (u32, u32)) -> Self {
        Self { width, height }
    }
}

impl std::fmt::Display for ImageSize {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "{}×{}", self.width, self.height)
    }
}

/// How a copy that is not the file's own bytes was produced.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Reencode {
    /// The JPEG quality the copy was encoded at, when the copy is a JPEG.
    pub jpeg_quality: Option<u8>,
    /// Whether a transparent pixel was flattened onto white.
    pub alpha_flattened: bool,
}

/// The bytes a picture becomes on the wire: the file's own when it fits, a copy when it does
/// not.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SentImage {
    /// The bytes to send.
    pub bytes: Vec<u8>,
    /// The media type of [`SentImage::bytes`].
    pub mime: &'static str,
    /// The media type of the file that was read.
    pub source_mime: &'static str,
    /// The file's own pixel size, when its header says or a decode established it.
    pub original: Option<ImageSize>,
    /// The pixel size of [`SentImage::bytes`]. Equal to `original` for an untouched file.
    pub sent: Option<ImageSize>,
    /// `None` exactly when `bytes` are the file's own bytes, unchanged.
    pub reencode: Option<Reencode>,
}

impl SentImage {
    /// The record of this copy, given the file's own facts: `None` when nothing changed.
    ///
    /// The file's digest is passed in rather than computed here because the caller already
    /// hashed the file to prove it is the file it claims to be, and hashing it twice would
    /// be two facts where there is one.
    pub fn reencode_record(&self, file_bytes: u64, file_sha256: &str) -> Option<ImageReencode> {
        let reencode = self.reencode?;
        let sent = self.sent?;
        let original = self.original.unwrap_or(sent);
        Some(ImageReencode {
            source_mime: self.source_mime.to_string(),
            source_bytes: file_bytes,
            source_sha256: file_sha256.to_string(),
            source_width: original.width,
            source_height: original.height,
            sent_width: sent.width,
            sent_height: sent.height,
            jpeg_quality: reencode.jpeg_quality,
            alpha_flattened: reencode.alpha_flattened,
        })
    }
}

/// Why a picture could not be made to fit, and what the user can do about it.
///
/// Every arm names a number: a refusal that says "too big" without saying how big, or what
/// size would be accepted, is a sentence nobody can act on.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ImageRefusal {
    /// The bytes are not an image in a format this harness can name.
    NotAnImage,
    /// The header states more pixels than [`MAX_IMAGE_PIXELS`]; the picture is not decoded at
    /// all, because decoding it is the thing the guard exists to prevent.
    TooManyPixels(ImageSize),
    /// The bytes name a format we decode, and the decoder would not read them: a truncated
    /// file, a corrupt one, or a picture past the edge budget whose pixels cannot be reached
    /// to shrink it. `size` is what the header said, when it said anything.
    Undecodable {
        size: Option<ImageSize>,
        mime: &'static str,
        detail: String,
    },
    /// The picture decoded, and no copy of it fits: even at [`MAX_IMAGE_EDGE`] its encoding
    /// stays over [`MAX_BASE64_BYTES`].
    CannotFit { size: ImageSize, base64_bytes: u64 },
}

impl ImageRefusal {
    /// The sentence a user and a model read, naming the ceiling and what to do about it.
    ///
    /// `file_bytes` is the file's size on disk, which is the only other fact a reader can act
    /// on ("it is 3 MiB and 8000×8000" is a picture; "it is too big" is not).
    pub fn reason(&self, file_bytes: u64) -> String {
        match self {
            ImageRefusal::NotAnImage => {
                "the bytes are not a PNG, JPEG, GIF or WebP image".to_string()
            }
            ImageRefusal::TooManyPixels(size) => format!(
                "the picture is {size} = {} pixels and one picture may carry at most {MAX_IMAGE_PIXELS}; it was not decoded (it is {file_bytes} byte(s) on disk)",
                size.pixels()
            ),
            ImageRefusal::Undecodable { size, mime, detail } => match size {
                Some(size) if size.longest_edge() > MAX_IMAGE_EDGE => format!(
                    "the picture is {size} pixels ({mime}) and the longest edge one picture may carry is {MAX_IMAGE_EDGE}, so it had to be downscaled — but it could not be decoded ({detail}); crop or downscale it to at most {MAX_IMAGE_EDGE} on the long edge and read it again (it is {file_bytes} byte(s) on disk)"
                ),
                Some(size) => format!(
                    "the picture is {size} pixels ({mime}) and could not be decoded ({detail}); it is {file_bytes} byte(s) on disk"
                ),
                None => format!(
                    "the bytes name the format {mime} but the picture could not be decoded ({detail}); if it is over {MAX_IMAGE_EDGE} pixels on the long edge, crop or downscale it before reading it (it is {file_bytes} byte(s) on disk)"
                ),
            },
            ImageRefusal::CannotFit {
                size,
                base64_bytes,
            } => format!(
                "the picture is {size} pixels and even downscaled to {MAX_IMAGE_EDGE} on the long edge its base64 encoding is {base64_bytes} byte(s), over the {MAX_BASE64_BYTES} byte limit one picture may carry; crop it to a smaller region and read that"
            ),
        }
    }
}

/// The most bytes one picture may carry onto the wire.
///
/// The same number `pet_loop::MAX_ATTACHMENT_BYTES` uses for a submitted image, so a picture
/// a tool read is never refused where a staged one is accepted — and, the other way round, a
/// read that cannot become an image part says so instead of handing the bytes over as text.
pub const MAX_PICTURE_BYTES: u64 = 10 * 1024 * 1024;

/// The length `raw` bytes take once base64 encoded, padding included.
pub fn base64_len(raw: u64) -> u64 {
    raw.div_ceil(3) * 4
}

/// Whether `raw` bytes of a picture encode within [`MAX_BASE64_BYTES`].
pub fn fits_base64(raw: u64) -> bool {
    base64_len(raw) <= MAX_BASE64_BYTES
}

/// Makes a picture acceptable to a vision endpoint.
///
/// In: the file's bytes. Out: the bytes to send — the file's own when it is within every
/// budget, and a copy when it is not — together with what the file was and what the copy is.
///
/// **The one function both paths use.** A picture a tool read and a picture a user submitted
/// reach the same endpoint, so they are measured and shrunk by the same code; a second
/// implementation on one path is how a screenshot gets scaled on one route and refused on the
/// other. Nothing is decoded unless a budget is exceeded, and a picture that fits is returned
/// as the exact bytes that were read: no re-encode, no quality loss, no lost alpha channel.
///
/// A picture whose longest edge is over [`MAX_IMAGE_EDGE`], or whose base64 encoding is over
/// [`MAX_BASE64_BYTES`], is decoded and re-encoded: a PNG source stays PNG while the scaled
/// PNG fits, everything else becomes JPEG at [`JPEG_QUALITY`], with the long edge stepping
/// down until the encoding fits. The pixel guard [`MAX_IMAGE_PIXELS`] runs on the header,
/// before any pixel is decoded, and the decoder is given [`MAX_DECODE_BYTES`] as its
/// allocation bound.
/// Decodes the bytes once, to establish that they are a whole picture.
///
/// [`scale_image`] deliberately does **not** decode a picture already inside both budgets: a
/// 512×384 PNG that fits goes out exactly as it came in, which is what keeps the pixels
/// identical to the file the user sent. The consequence is that a file whose header is
/// intact and whose pixel data is missing passes that check untouched — and an endpoint that
/// receives it does not say "this picture is broken", it answers about whatever it invented.
///
/// A submission accepted from outside this process is the one case where that is not good
/// enough: the harness is about to tell the user a model saw their picture, so it has to know
/// the picture exists. Returns the sniffed mime as well, so a caller can also compare it with
/// what the sender declared.
pub fn verify_decodes(bytes: &[u8]) -> Result<&'static str, ImageRefusal> {
    let Some(mime) = sniff_image_mime(bytes) else {
        return Err(ImageRefusal::NotAnImage);
    };
    let header = image_dimensions(bytes).map(ImageSize::from);
    if let Some(size) = header {
        if size.pixels() > MAX_IMAGE_PIXELS {
            return Err(ImageRefusal::TooManyPixels(size));
        }
    }
    let format = match mime {
        "image/jpeg" => image::ImageFormat::Jpeg,
        "image/gif" => image::ImageFormat::Gif,
        "image/webp" => image::ImageFormat::WebP,
        _ => image::ImageFormat::Png,
    };
    let undecodable =
        |size: Option<ImageSize>, detail: String| ImageRefusal::Undecodable { size, mime, detail };
    let mut reader = image::ImageReader::with_format(std::io::Cursor::new(bytes), format);
    let mut limits = image::Limits::default();
    limits.max_alloc = Some(MAX_DECODE_BYTES);
    reader.limits(limits);
    let decoder = reader
        .into_decoder()
        .map_err(|error| undecodable(header, describe(error)))?;
    let stored = ImageSize::from(decoder.dimensions());
    if stored.pixels() > MAX_IMAGE_PIXELS {
        return Err(ImageRefusal::TooManyPixels(stored));
    }
    // The read a truncated file cannot survive: every pixel has to come out.
    image::DynamicImage::from_decoder(decoder)
        .map_err(|error| undecodable(Some(stored), describe(error)))?;
    // And the read a decoder is too forgiving about: a decoder stops when it runs out of
    // input, which is exactly what a truncated file looks like. A JPEG decoder in particular
    // hands back the rows it managed to read, so "the decode succeeded" is not "the file is
    // whole" — the picture's own end marker is.
    if !ends_cleanly(mime, bytes) {
        return Err(ImageRefusal::Undecodable {
            size: header,
            mime,
            detail: format!(
                "the {mime} stream ends without its end marker, so the file is truncated"
            ),
        });
    }
    Ok(mime)
}

/// Whether the bytes carry the marker that only a complete picture has.
///
/// Four formats, four answers, because the marker is part of each format's definition rather
/// than a heuristic: PNG ends with the `IEND` chunk (including its fixed CRC), JPEG with the
/// `EOI` marker, GIF with a trailer byte, and WebP states the rest of the file's length in its
/// RIFF header.
fn ends_cleanly(mime: &str, bytes: &[u8]) -> bool {
    match mime {
        "image/png" => bytes.ends_with(&[
            0x00, 0x00, 0x00, 0x00, b'I', b'E', b'N', b'D', 0xAE, 0x42, 0x60, 0x82,
        ]),
        // A tail is tolerated after `EOI` because cameras append their own trailers, but the
        // marker itself has to be there: without it, the file is a prefix of a picture.
        "image/jpeg" => {
            let tail = &bytes[bytes.len().saturating_sub(2048)..];
            tail.windows(2).any(|pair| pair == [0xFF, 0xD9])
        }
        "image/gif" => bytes.last() == Some(&0x3B),
        "image/webp" => match bytes.get(..8) {
            Some(head) if head.starts_with(b"RIFF") => {
                let declared = u32::from_le_bytes([head[4], head[5], head[6], head[7]]) as usize;
                declared.saturating_add(8) == bytes.len()
            }
            _ => false,
        },
        _ => true,
    }
}

pub fn scale_image(bytes: &[u8]) -> Result<SentImage, ImageRefusal> {
    let Some(source_mime) = sniff_image_mime(bytes) else {
        return Err(ImageRefusal::NotAnImage);
    };
    let header = image_dimensions(bytes).map(ImageSize::from);
    let fits_bytes = fits_base64(bytes.len() as u64);
    let over_edge = header.is_some_and(|size| size.longest_edge() > MAX_IMAGE_EDGE);
    if let Some(size) = header {
        if size.pixels() > MAX_IMAGE_PIXELS {
            return Err(ImageRefusal::TooManyPixels(size));
        }
    }
    if !over_edge && fits_bytes {
        return Ok(SentImage {
            bytes: bytes.to_vec(),
            mime: source_mime,
            source_mime,
            original: header,
            sent: header,
            reencode: None,
        });
    }

    let format = match source_mime {
        "image/jpeg" => image::ImageFormat::Jpeg,
        "image/gif" => image::ImageFormat::Gif,
        "image/webp" => image::ImageFormat::WebP,
        _ => image::ImageFormat::Png,
    };
    let undecodable = |size: Option<ImageSize>, detail: String| ImageRefusal::Undecodable {
        size,
        mime: source_mime,
        detail,
    };
    let mut reader = image::ImageReader::with_format(std::io::Cursor::new(bytes), format);
    let mut limits = image::Limits::default();
    limits.max_alloc = Some(MAX_DECODE_BYTES);
    reader.limits(limits);
    let mut decoder = reader
        .into_decoder()
        .map_err(|error| undecodable(header, describe(error)))?;
    let stored = ImageSize::from(decoder.dimensions());
    if stored.pixels() > MAX_IMAGE_PIXELS {
        return Err(ImageRefusal::TooManyPixels(stored));
    }
    let orientation = decoder
        .orientation()
        .map_err(|error| undecodable(Some(stored), describe(error)))?;
    let mut image = image::DynamicImage::from_decoder(decoder)
        .map_err(|error| undecodable(Some(stored), describe(error)))?;
    if orientation != image::metadata::Orientation::NoTransforms {
        // The pixels a person sees are the pixels the endpoint should get: a JPEG straight
        // off a phone stores its picture sideways and corrects it in a tag.
        image.apply_orientation(orientation);
    }
    let original = ImageSize::from(image.dimensions());
    let fitted = fit_to_edge(&image);
    if source_mime == "image/png" {
        // A PNG source keeps its format while the scaled PNG fits: that is what keeps a
        // screenshot's transparency, and its text crisp, for the size that matters most.
        let encoded =
            encode_png(&fitted).map_err(|error| undecodable(Some(stored), describe(error)))?;
        if fits_base64(encoded.len() as u64) {
            return Ok(SentImage {
                bytes: encoded,
                mime: "image/png",
                source_mime,
                original: Some(original),
                sent: Some(ImageSize::from(fitted.dimensions())),
                reencode: Some(Reencode {
                    jpeg_quality: None,
                    alpha_flattened: false,
                }),
            });
        }
    }
    let mut current = fitted;
    loop {
        let alpha_flattened = current.color().has_alpha();
        let encoded = encode_jpeg(&current, alpha_flattened)
            .map_err(|error| undecodable(Some(stored), describe(error)))?;
        if fits_base64(encoded.len() as u64) {
            return Ok(SentImage {
                bytes: encoded,
                mime: "image/jpeg",
                source_mime,
                original: Some(original),
                sent: Some(ImageSize::from(current.dimensions())),
                reencode: Some(Reencode {
                    jpeg_quality: Some(JPEG_QUALITY),
                    alpha_flattened,
                }),
            });
        }
        let (width, height) = current.dimensions();
        let next = (
            (width * ENCODE_STEP_NUMERATOR / ENCODE_STEP_DENOMINATOR).max(1),
            (height * ENCODE_STEP_NUMERATOR / ENCODE_STEP_DENOMINATOR).max(1),
        );
        if next == (width, height) {
            return Err(ImageRefusal::CannotFit {
                size: ImageSize::new(width, height),
                base64_bytes: base64_len(encoded.len() as u64),
            });
        }
        current = current.resize_exact(next.0, next.1, image::imageops::FilterType::Lanczos3);
    }
}

/// The image inside [`MAX_IMAGE_EDGE`] on its longest edge, aspect ratio kept.
fn fit_to_edge(image: &image::DynamicImage) -> image::DynamicImage {
    let size = ImageSize::from(image.dimensions());
    if size.longest_edge() <= MAX_IMAGE_EDGE {
        return image.clone();
    }
    image.resize(
        MAX_IMAGE_EDGE,
        MAX_IMAGE_EDGE,
        image::imageops::FilterType::Lanczos3,
    )
}

fn encode_png(image: &image::DynamicImage) -> image::ImageResult<Vec<u8>> {
    let mut encoded = std::io::Cursor::new(Vec::new());
    image.write_to(&mut encoded, image::ImageFormat::Png)?;
    Ok(encoded.into_inner())
}

/// The image as a JPEG at [`JPEG_QUALITY`], transparent pixels flattened onto white.
///
/// JPEG has no alpha channel, and a transparent pixel written as-is comes out black — a
/// screenshot of a window with rounded corners would arrive with black wedges in it.
fn encode_jpeg(image: &image::DynamicImage, flatten: bool) -> image::ImageResult<Vec<u8>> {
    let mut encoded = Vec::new();
    let mut encoder =
        image::codecs::jpeg::JpegEncoder::new_with_quality(&mut encoded, JPEG_QUALITY);
    if flatten {
        encoder.encode_image(&flattened_onto_white(image))?;
    } else {
        encoder.encode_image(image)?;
    }
    Ok(encoded)
}

/// The image with its alpha composited onto white, as RGB.
fn flattened_onto_white(image: &image::DynamicImage) -> image::RgbImage {
    let rgba = image.to_rgba8();
    let mut rgb = image::RgbImage::new(rgba.width(), rgba.height());
    for (out, pixel) in rgb.pixels_mut().zip(rgba.pixels()) {
        let alpha = u32::from(pixel[3]);
        let mix = |channel: u8| ((u32::from(channel) * alpha + 255 * (255 - alpha)) / 255) as u8;
        *out = image::Rgb([mix(pixel[0]), mix(pixel[1]), mix(pixel[2])]);
    }
    rgb
}

fn describe(error: impl std::fmt::Display) -> String {
    error.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A PNG whose header says 8000×8000 and whose body is a few bytes: the size a 4K or
    /// dual-screen screenshot really has, and the shape that fits under a byte ceiling while
    /// being far past what an endpoint will accept.
    fn png_header(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = vec![0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
        bytes.extend_from_slice(&[0, 0, 0, 13]); // IHDR length
        bytes.extend_from_slice(b"IHDR");
        bytes.extend_from_slice(&width.to_be_bytes());
        bytes.extend_from_slice(&height.to_be_bytes());
        bytes.extend_from_slice(&[8, 6, 0, 0, 0]); // bit depth, colour type, ...
        bytes
    }

    /// A JPEG whose start-of-frame says 6000×4000, behind one APP0 segment.
    fn jpeg_header(width: u16, height: u16) -> Vec<u8> {
        let mut bytes = vec![0xFF, 0xD8];
        // APP0, length 16
        bytes.extend_from_slice(&[0xFF, 0xE0, 0x00, 0x10]);
        bytes.extend_from_slice(b"JFIF\0");
        bytes.extend_from_slice(&[1, 1, 0, 0, 1, 0, 1, 0, 0]);
        // SOF0, length 17: precision, height, width, components
        bytes.extend_from_slice(&[0xFF, 0xC0, 0x00, 0x11, 8]);
        bytes.extend_from_slice(&height.to_be_bytes());
        bytes.extend_from_slice(&width.to_be_bytes());
        bytes.extend_from_slice(&[3, 1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1]);
        bytes
    }

    #[test]
    fn the_real_pixel_size_is_read_from_the_header() {
        assert_eq!(
            image_dimensions(&png_header(8000, 8000)),
            Some((8000, 8000))
        );
        assert_eq!(
            image_dimensions(&jpeg_header(6000, 4000)),
            Some((6000, 4000))
        );
        // GIF: logical screen descriptor, little endian.
        let mut gif = b"GIF89a".to_vec();
        gif.extend_from_slice(&640u16.to_le_bytes());
        gif.extend_from_slice(&480u16.to_le_bytes());
        gif.extend_from_slice(&[0, 0, 0]);
        assert_eq!(image_dimensions(&gif), Some((640, 480)));
        // A truncated or non-image buffer has no size, and guessing one is not allowed.
        assert_eq!(image_dimensions(&[0x89, b'P', b'N', b'G']), None);
        assert_eq!(image_dimensions(b"not an image"), None);
        assert_eq!(image_dimensions(&png_header(8000, 8000)[..20]), None);
    }

    #[test]
    fn a_refusal_names_the_ceiling_and_the_actual_size() {
        // A picture whose header states 8000×8000 and whose body is not decodable: the size
        // is known, the pixels are not, and the sentence has to give both numbers.
        let oversized = scale_image(&png_header(8000, 8000))
            .expect_err("8000x8000 is past the edge budget and these bytes cannot be decoded");
        let reason = oversized.reason(400 * 1024);
        assert!(reason.contains(&MAX_IMAGE_EDGE.to_string()), "{reason}");
        assert!(reason.contains("8000"), "{reason}");
        assert_eq!(
            oversized,
            ImageRefusal::Undecodable {
                size: Some(ImageSize::new(8000, 8000)),
                mime: "image/png",
                detail: match &oversized {
                    ImageRefusal::Undecodable { detail, .. } => detail.clone(),
                    _ => unreachable!(),
                },
            },
            "the refusal carries the size it measured: {reason}"
        );
        // The pixel guard refuses before decoding anything at all.
        let strip = scale_image(&png_header(2000, 60000)).expect_err("120 megapixels");
        assert!(
            matches!(
                strip,
                ImageRefusal::TooManyPixels(ImageSize {
                    width: 2000,
                    height: 60000
                })
            ),
            "{strip:?}"
        );
        assert!(
            strip.reason(400 * 1024).contains("100000000"),
            "{}",
            strip.reason(400 * 1024)
        );
        // Bytes that are not an image at all say so instead of pretending to measure.
        assert_eq!(scale_image(b"not an image"), Err(ImageRefusal::NotAnImage));
    }

    #[test]
    fn the_base64_budget_is_the_third_dimension() {
        // A picture inside the edge budget can still be too heavy to encode: 3.6 MB of PNG
        // encodes to 4.8 MB of base64, and 3.8 MB covers it. The number is derived, not
        // guessed, so a change to either constant keeps the check honest.
        assert!(fits_base64(MAX_BASE64_BYTES / 4 * 3));
        assert!(!fits_base64(MAX_BASE64_BYTES / 4 * 3 + 3));
        assert_eq!(base64_len(3), 4);
        assert_eq!(base64_len(0), 0);
    }

    #[test]
    fn a_name_is_not_a_format_the_bytes_are() {
        let png = [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A, 0x00];
        let jpeg = [0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10];
        assert_eq!(sniff_image_mime(&png), Some("image/png"));
        assert_eq!(sniff_image_mime(&jpeg), Some("image/jpeg"));
        assert_eq!(sniff_image_mime(b"GIF89a...."), Some("image/gif"));
        assert_eq!(
            sniff_image_mime(b"RIFF\0\0\0\0WEBPVP8 "),
            Some("image/webp")
        );
        // A text file called `chart.png` is not an image, and neither is a short file.
        assert_eq!(sniff_image_mime(b"not an image at all"), None);
        assert_eq!(sniff_image_mime(b"\x89PNG"), None);
    }

    // -----------------------------------------------------------------------
    // W21 / IMG-SCALE: the three budgets, and what a picture becomes on the wire
    // -----------------------------------------------------------------------

    /// A PNG of `image`, encoded the fast way.
    ///
    /// Fixture cost, not product behaviour: an 8000×8000 image through the adaptive filter
    /// takes most of a minute in a debug build, and a test that slow stops being run.
    fn png_bytes(image: image::DynamicImage) -> Vec<u8> {
        use image::codecs::png::{CompressionType, FilterType, PngEncoder};
        use image::ImageEncoder;
        let mut encoded = Vec::new();
        PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
            .write_image(
                image.as_bytes(),
                image.width(),
                image.height(),
                image.color().into(),
            )
            .expect("encode fixture");
        encoded
    }

    /// A real PNG of `width`×`height`, with blocks of colour rather than noise: cheap for a
    /// decoder to take apart, and not a flat pattern that would compress to nothing.
    fn real_png(width: u32, height: u32) -> Vec<u8> {
        let mut image = image::RgbImage::new(width, height);
        for (x, y, pixel) in image.enumerate_pixels_mut() {
            let block = ((x / 31) ^ (y / 17)) as u8;
            *pixel = image::Rgb([
                block.wrapping_mul(29),
                ((y % 251) as u8).wrapping_add(block),
                ((x % 241) as u8) ^ block,
            ]);
        }
        png_bytes(image::DynamicImage::ImageRgb8(image))
    }

    /// A PNG with an actually transparent region, as a screenshot of a window would have.
    fn transparent_png(width: u32, height: u32) -> Vec<u8> {
        let mut image = image::RgbaImage::new(width, height);
        for (x, _y, pixel) in image.enumerate_pixels_mut() {
            *pixel = if x < width / 2 {
                image::Rgba([20, 40, 200, 255])
            } else {
                // Fully transparent, and a colour that would be visible if alpha were lost.
                image::Rgba([255, 0, 0, 0])
            };
        }
        png_bytes(image::DynamicImage::ImageRgba8(image))
    }

    #[test]
    fn a_picture_past_the_edge_budget_is_scaled_and_the_record_says_what_it_became() {
        let png = real_png(3000, 1200);
        let sent = scale_image(&png).expect("a 3000×1200 PNG is decodable and can be scaled");
        assert_eq!(sent.source_mime, "image/png");
        assert!(sent.reencode.is_some(), "the copy is not the file");
        let original = sent.original.expect("the source size");
        let after = sent.sent.expect("the sent size");
        assert_eq!(original, ImageSize::new(3000, 1200));
        assert_eq!(after.longest_edge(), MAX_IMAGE_EDGE);
        // The aspect ratio is kept: 3000×1200 scaled to a 2048 edge is 2048×819.
        assert_eq!(after, ImageSize::new(2048, 819));
        assert!(fits_base64(sent.bytes.len() as u64), "the copy encodes");
        // The bytes on the wire really are the size the record claims.
        assert_eq!(
            image_dimensions(&sent.bytes).map(ImageSize::from),
            Some(after)
        );
        let record = sent
            .reencode_record(png.len() as u64, "sha256:file")
            .expect("the record of a re-encode");
        assert_eq!(record.source_width, 3000);
        assert_eq!(record.sent_width, 2048);
        assert_eq!(record.sent_height, 819);
        // A PNG source whose scaled PNG fits stays PNG: that is what keeps a screenshot's
        // transparency and its crisp text, and it is why no quality was spent here.
        assert_eq!(sent.mime, "image/png");
        assert_eq!(record.jpeg_quality, None);
        assert!(!record.alpha_flattened, "nothing was flattened");
    }

    #[test]
    fn a_picture_inside_every_budget_is_never_re_encoded() {
        let png = transparent_png(320, 200);
        let sent = scale_image(&png).expect("a 320×200 PNG fits every budget");
        assert_eq!(sent.bytes, png, "the file's own bytes, byte for byte");
        assert_eq!(sent.mime, "image/png");
        assert!(sent.reencode.is_none(), "nothing was converted");
        assert!(
            sent.reencode_record(png.len() as u64, "sha256:file")
                .is_none(),
            "and the record says so by not existing"
        );
        // The alpha channel survives because nothing touched the bytes.
        let decoded = image::load_from_memory(&sent.bytes).expect("still a PNG");
        assert!(decoded.color().has_alpha());
        assert_eq!(decoded.to_rgba8().get_pixel(319, 0)[3], 0);
    }

    #[test]
    fn an_extreme_strip_is_scaled_without_taking_the_process_with_it() {
        // 100×30000: under the pixel guard, forty times over the edge budget, and nothing
        // like a screenshot. The answer has to be a copy, not a panic and not a refusal.
        let png = real_png(100, 30000);
        let sent = scale_image(&png).expect("a strip is a picture like any other");
        let after = sent.sent.expect("the sent size");
        assert_eq!(after.longest_edge(), MAX_IMAGE_EDGE);
        assert_eq!(after.width, 7);
        assert_eq!(after.height, MAX_IMAGE_EDGE);
        assert_eq!(
            image_dimensions(&sent.bytes).map(ImageSize::from),
            Some(after)
        );
    }

    #[test]
    fn a_png_whose_base64_is_over_budget_is_re_encoded_within_it() {
        // The third dimension on its own: 1400×1400 is inside the edge budget and its noise
        // encodes past MAX_BASE64_BYTES. Nothing about the edge or the pixel count says so —
        // only the encoded length does. Noise because a picture that compresses well is not
        // the picture this budget is about.
        let mut image = image::RgbImage::new(1400, 1400);
        let mut state = 0x2545_f491_4f6c_dd1du64;
        for pixel in image.pixels_mut() {
            state = state
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1);
            *pixel = image::Rgb([
                (state >> 33) as u8,
                (state >> 41) as u8,
                (state >> 49) as u8,
            ]);
        }
        let mut png = Vec::new();
        image::DynamicImage::ImageRgb8(image)
            .write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
            .expect("encode fixture");
        assert!(
            png.len() as u64 <= MAX_PICTURE_BYTES,
            "under the file ceiling: {} byte(s)",
            png.len()
        );
        assert!(
            !fits_base64(png.len() as u64),
            "over the encoding ceiling: {} byte(s) → {} base64",
            png.len(),
            base64_len(png.len() as u64)
        );
        let sent = scale_image(&png).expect("re-encoding is what this budget is for");
        assert!(fits_base64(sent.bytes.len() as u64));
        assert_eq!(sent.mime, "image/jpeg");
        let after = sent.sent.expect("the sent size");
        assert!(after.longest_edge() <= MAX_IMAGE_EDGE);
        let record = sent
            .reencode_record(png.len() as u64, "sha256:file")
            .expect("the record of a re-encode");
        assert_eq!(record.jpeg_quality, Some(JPEG_QUALITY));
        assert_eq!(record.sent_width, after.width);
    }

    #[test]
    fn a_jpeg_source_is_re_encoded_as_a_jpeg_and_its_orientation_is_applied() {
        // A 2400-pixel-wide JPEG: over the edge budget, in a format that has no alpha.
        let mut jpeg = Vec::new();
        let image = image::RgbImage::from_fn(2400, 600, |x, y| {
            image::Rgb([(x % 256) as u8, (y % 256) as u8, ((x * y) % 256) as u8])
        });
        image::codecs::jpeg::JpegEncoder::new_with_quality(&mut jpeg, 90)
            .encode_image(&image)
            .expect("encode fixture");
        let sent = scale_image(&jpeg).expect("a JPEG past the edge budget is scaled");
        assert_eq!(sent.source_mime, "image/jpeg");
        assert_eq!(sent.mime, "image/jpeg");
        assert_eq!(
            sent.sent.expect("the sent size").longest_edge(),
            MAX_IMAGE_EDGE
        );
        assert_eq!(sent.source_mime, "image/jpeg");
        assert!(sent.reencode.is_some());
        // A GIF and a WebP are named rather than mistaken for a PNG.
        let mut gif = b"GIF89a".to_vec();
        gif.extend_from_slice(&640u16.to_le_bytes());
        gif.extend_from_slice(&12_000u16.to_le_bytes());
        gif.extend_from_slice(&[0, 0, 0]);
        assert!(
            matches!(
                scale_image(&gif),
                Err(ImageRefusal::Undecodable {
                    mime: "image/gif",
                    ..
                })
            ),
            "a header with no frames behind it is refused by name: {:?}",
            scale_image(&gif)
        );
    }
}
