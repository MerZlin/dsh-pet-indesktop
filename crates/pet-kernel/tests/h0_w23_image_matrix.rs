//! N03 / W23: the picture matrix — the shapes real material actually arrives in.
//!
//! `h0_w21_image_scale.rs` proves the two routes (`fs.read` and a submitted attachment) send
//! *the same copy*; this file asks the harder question about the one function they share:
//! does it behave correctly on the material people really hand an agent — a 64-megapixel
//! photo, a wide banner, a tall page capture, both sides of the 2048 edge budget, a small
//! transparent icon that must not lose a bit, a file that is not a picture, a header that
//! promises more pixels than any decoder should be asked for, an animated GIF, a 16-bit PNG,
//! and a JPEG whose pixels are stored sideways because a phone wrote an EXIF tag.
//!
//! Everything is measured from `pet_kernel::media::scale_image`'s own output. Where a shape
//! is **not** covered, the reason is written down in the report rather than simulated here:
//! this crate's encoder set has no indexed-colour or interlaced PNG writer, and a fixture
//! that cannot be produced is a hole in the matrix, not a passing test.

use pet_kernel::media::{scale_image, ImageRefusal, ImageSize, MAX_IMAGE_EDGE, MAX_IMAGE_PIXELS};

// ---------------------------------------------------------------------------
// Fixtures: deterministic bytes, no files on disk.
// ---------------------------------------------------------------------------

fn pattern(x: u32, y: u32) -> [u8; 3] {
    let band = ((y / 61) ^ (x / 512)) as u8;
    [
        band.wrapping_mul(37),
        ((y % 251) as u8).wrapping_add(band),
        (x % 256) as u8 ^ band,
    ]
}

fn png_rgb(width: u32, height: u32) -> Vec<u8> {
    use image::codecs::png::{CompressionType, FilterType, PngEncoder};
    use image::ImageEncoder;
    let image = image::RgbImage::from_fn(width, height, |x, y| image::Rgb(pattern(x, y)));
    let mut encoded = Vec::new();
    PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
        .write_image(
            image.as_raw(),
            width,
            height,
            image::ExtendedColorType::Rgb8,
        )
        .expect("encode png");
    encoded
}

/// A transparent icon: alpha ramps so "the alpha channel survived" is measurable.
fn png_rgba(width: u32, height: u32) -> Vec<u8> {
    use image::codecs::png::{CompressionType, FilterType, PngEncoder};
    use image::ImageEncoder;
    let image = image::RgbaImage::from_fn(width, height, |x, y| {
        let [r, g, b] = pattern(x, y);
        image::Rgba([r, g, b, (x % 256) as u8])
    });
    let mut encoded = Vec::new();
    PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
        .write_image(
            image.as_raw(),
            width,
            height,
            image::ExtendedColorType::Rgba8,
        )
        .expect("encode png");
    encoded
}

/// A 16-bit-per-channel PNG: what a scanner or a screenshot of an HDR display produces.
fn png_rgb16(width: u32, height: u32) -> Vec<u8> {
    use image::codecs::png::{CompressionType, FilterType, PngEncoder};
    use image::ImageEncoder;
    let image = image::ImageBuffer::<image::Rgb<u16>, Vec<u16>>::from_fn(width, height, |x, y| {
        let [r, g, b] = pattern(x, y);
        image::Rgb([u16::from(r) * 257, u16::from(g) * 257, u16::from(b) * 257])
    });
    let mut encoded = Vec::new();
    let raw = bytemuck_cast(&image);
    PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
        .write_image(&raw, width, height, image::ExtendedColorType::Rgb16)
        .expect("encode 16-bit png");
    encoded
}

/// `ImageBuffer<Rgb<u16>>` → the raw little-endian bytes the encoder wants.
fn bytemuck_cast(image: &image::ImageBuffer<image::Rgb<u16>, Vec<u16>>) -> Vec<u8> {
    image
        .as_raw()
        .iter()
        .flat_map(|sample| sample.to_ne_bytes())
        .collect()
}

fn gif_rgba(width: u32, height: u32) -> Vec<u8> {
    use image::codecs::gif::{GifEncoder, Repeat};
    let mut frames = Vec::new();
    {
        let mut encoder = GifEncoder::new(&mut frames);
        encoder.set_repeat(Repeat::Infinite).expect("repeat");
        for shift in [0u32, 40] {
            let frame = image::RgbaImage::from_fn(width, height, |x, y| {
                let [r, g, b] = pattern(x, y);
                image::Rgba([r, g, b, if (x + shift) % 97 == 0 { 0 } else { 255 }])
            });
            encoder
                .encode_frame(image::Frame::new(frame))
                .expect("encode gif frame");
        }
    }
    frames
}

fn jpeg_rgb(width: u32, height: u32) -> Vec<u8> {
    use image::codecs::jpeg::JpegEncoder;
    use image::ImageEncoder;
    let image = image::RgbImage::from_fn(width, height, |x, y| image::Rgb(pattern(x, y)));
    let mut encoded = Vec::new();
    JpegEncoder::new_with_quality(&mut encoded, 90)
        .write_image(
            image.as_raw(),
            width,
            height,
            image::ExtendedColorType::Rgb8,
        )
        .expect("encode jpeg");
    encoded
}

/// A JPEG with a minimal EXIF APP1 carrying `Orientation`, inserted right after SOI.
///
/// This is what a phone writes: the stored pixels are sideways and the tag says how to turn
/// them. `6` means "rotate 90° clockwise to display".
fn jpeg_with_exif_orientation(jpeg: &[u8], orientation: u16) -> Vec<u8> {
    assert_eq!(&jpeg[..2], [0xFF, 0xD8], "a JPEG starts with SOI");
    let mut tiff = Vec::new();
    tiff.extend_from_slice(b"II"); // little endian
    tiff.extend_from_slice(&0x2Au16.to_le_bytes());
    tiff.extend_from_slice(&8u32.to_le_bytes()); // IFD0 starts right after the header
    tiff.extend_from_slice(&1u16.to_le_bytes()); // one entry
    tiff.extend_from_slice(&0x0112u16.to_le_bytes()); // Orientation
    tiff.extend_from_slice(&3u16.to_le_bytes()); // SHORT
    tiff.extend_from_slice(&1u32.to_le_bytes()); // count
    tiff.extend_from_slice(&orientation.to_le_bytes());
    tiff.extend_from_slice(&[0, 0]); // the remaining two bytes of the value slot
    tiff.extend_from_slice(&0u32.to_le_bytes()); // no next IFD

    let mut payload = Vec::new();
    payload.extend_from_slice(b"Exif\0\0");
    payload.extend_from_slice(&tiff);
    let length = (payload.len() + 2) as u16;

    let mut out = Vec::new();
    out.extend_from_slice(&jpeg[..2]);
    out.extend_from_slice(&[0xFF, 0xE1]);
    out.extend_from_slice(&length.to_be_bytes());
    out.extend_from_slice(&payload);
    out.extend_from_slice(&jpeg[2..]);
    out
}

fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &byte in bytes {
        crc ^= u32::from(byte);
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

/// A PNG that is nothing but a signature and an IHDR declaring `width × height`.
///
/// It exists to prove the pixel guard runs on the header: a real 20 000² picture cannot be
/// produced here, and producing one is exactly the thing the guard forbids.
fn png_header_only(width: u32, height: u32) -> Vec<u8> {
    let mut out = vec![0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
    let mut ihdr = Vec::new();
    ihdr.extend_from_slice(b"IHDR");
    ihdr.extend_from_slice(&width.to_be_bytes());
    ihdr.extend_from_slice(&height.to_be_bytes());
    ihdr.extend_from_slice(&[8, 2, 0, 0, 0]); // 8-bit truecolour, deflate, adaptive, no interlace
    out.extend_from_slice(&13u32.to_be_bytes());
    out.extend_from_slice(&ihdr);
    out.extend_from_slice(&crc32(&ihdr).to_be_bytes());
    out
}

// ---------------------------------------------------------------------------
// 1. The large end of the matrix.
// ---------------------------------------------------------------------------

#[test]
fn a_64_megapixel_picture_is_scaled_to_the_edge_and_is_a_copy() {
    let png = png_rgb(8000, 8000);
    let sent = scale_image(&png).expect("a 64-megapixel PNG is scalded, not refused");
    assert_eq!(
        sent.original,
        Some(ImageSize::new(8000, 8000)),
        "the record has to name what the file was"
    );
    let size = sent.sent.expect("a copy has a measured size");
    assert_eq!(size.longest_edge(), MAX_IMAGE_EDGE);
    assert!(sent.reencode.is_some(), "the bytes are a copy: {sent:?}");
    assert_ne!(sent.bytes, png, "a copy is not the file's bytes");
    assert!(
        pet_kernel::media::MAX_PICTURE_BYTES >= sent.bytes.len() as u64,
        "the copy stays under the file ceiling"
    );
}

#[test]
fn a_wide_strip_and_a_tall_strip_keep_their_aspect_ratio() {
    for (width, height) in [(8000u32, 200u32), (200, 8000)] {
        let sent = scale_image(&png_rgb(width, height)).expect("a strip scales");
        let size = sent.sent.expect("a copy has a measured size");
        assert_eq!(size.longest_edge(), MAX_IMAGE_EDGE, "{size}");
        // The short edge follows the ratio, rounded to a whole pixel: 200 × 2048 / 8000 is
        // 51.2, so 51 or 52 are the only honest answers. A wrong axis (both edges at 2048,
        // or the short edge left at 200) is what this rejects.
        let expected = (u64::from(width.min(height)) * u64::from(MAX_IMAGE_EDGE)
            / u64::from(width.max(height))) as u32;
        let short = size.width.min(size.height);
        assert!(
            short.abs_diff(expected) <= 1,
            "{width}×{height} became {size}: the short edge should be about {expected}"
        );
        assert!(
            size.width.min(size.height) < MAX_IMAGE_EDGE,
            "{width}×{height} became {size}: a strip must not become a square"
        );
    }
}

// ---------------------------------------------------------------------------
// 2. The budget boundary: inside is the file's own bytes, outside is a copy.
// ---------------------------------------------------------------------------

#[test]
fn the_edge_budget_is_inclusive_at_the_edge_and_a_copy_past_it() {
    for edge in [2047u32, MAX_IMAGE_EDGE] {
        let png = png_rgb(edge, 64);
        let sent = scale_image(&png).expect("a picture inside the edge budget is accepted");
        assert!(
            sent.reencode.is_none(),
            "{edge} is inside {MAX_IMAGE_EDGE} and must not be re-encoded"
        );
        assert_eq!(sent.bytes, png, "{edge}: the bytes are the file's own");
        assert_eq!(sent.mime, "image/png");
    }
    let over = png_rgb(MAX_IMAGE_EDGE + 1, 64);
    let sent = scale_image(&over).expect("one pixel past the budget is a copy, not a refusal");
    assert!(sent.reencode.is_some());
    assert_eq!(sent.sent.expect("size").longest_edge(), MAX_IMAGE_EDGE);
}

#[test]
fn a_small_transparent_picture_travels_as_its_own_bytes() {
    let png = png_rgba(512, 512);
    let sent = scale_image(&png).expect("a small transparent picture fits");
    assert!(
        sent.reencode.is_none(),
        "nothing was over budget, so nothing may be re-encoded"
    );
    assert_eq!(sent.bytes, png, "every bit, including the alpha channel");
    assert_eq!(sent.mime, "image/png");
}

// ---------------------------------------------------------------------------
// 3. Refusals: named, with a number, before any decode that would hurt.
// ---------------------------------------------------------------------------

#[test]
fn bytes_that_are_not_a_picture_are_refused_by_name() {
    let text = b"this is a text file someone renamed to shot.png".to_vec();
    let refusal = scale_image(&text).expect_err("text is not a picture");
    assert_eq!(refusal, ImageRefusal::NotAnImage);
    // The sentence a user reads has to name the accepted formats.
    let reason = refusal.reason(text.len() as u64);
    for format in ["PNG", "JPEG", "GIF", "WebP"] {
        assert!(reason.contains(format), "{reason}");
    }
}

/// A size whose pixel count is over [`MAX_IMAGE_PIXELS`], kept in a function so the check
/// below is a real comparison rather than an assertion on a literal.
fn over_the_pixel_guard() -> (u32, u32) {
    (20_000, 20_000)
}

#[test]
fn a_header_that_promises_too_many_pixels_is_refused_before_any_decode() {
    let (width, height) = over_the_pixel_guard();
    assert!(
        u64::from(width) * u64::from(height) > MAX_IMAGE_PIXELS,
        "the fixture has to be over the pixel guard to test it"
    );
    let header = png_header_only(width, height);
    let refusal = scale_image(&header).expect_err("400 megapixels is over the guard");
    match refusal {
        ImageRefusal::TooManyPixels(size) => {
            assert_eq!(size, ImageSize::new(width, height));
        }
        other => panic!("the guard reads the header, so the arm is TooManyPixels: {other:?}"),
    }
}

#[test]
fn a_truncated_picture_is_refused_with_the_size_it_claimed() {
    // A real PNG cut after its header: the header is readable, the pixels are not.
    let mut truncated = png_rgb(4000, 400);
    truncated.truncate(400);
    let refusal = scale_image(&truncated).expect_err("a truncated picture cannot be shrunk");
    match refusal {
        ImageRefusal::Undecodable { size, mime, detail } => {
            assert_eq!(mime, "image/png");
            assert_eq!(
                size,
                Some(ImageSize::new(4000, 400)),
                "the header still named the size"
            );
            assert!(
                !detail.is_empty(),
                "a refusal without a detail is unactionable"
            );
        }
        other => panic!("expected Undecodable, got {other:?}"),
    }
}

// ---------------------------------------------------------------------------
// 4. Formats that are not plain 8-bit PNG.
// ---------------------------------------------------------------------------

#[test]
fn an_animated_gif_contributes_its_first_frame() {
    let gif = gif_rgba(4000, 300);
    let sent = scale_image(&gif).expect("an animated GIF scales from its first frame");
    assert_eq!(sent.source_mime, "image/gif");
    assert_eq!(sent.sent.expect("size").longest_edge(), MAX_IMAGE_EDGE);
    assert!(sent.reencode.is_some());
}

#[test]
fn a_sixteen_bit_png_can_be_scaled() {
    let png = png_rgb16(4000, 400);
    let sent = scale_image(&png).expect("a 16-bit-per-channel PNG scales");
    assert_eq!(sent.source_mime, "image/png");
    // Not just "something came out": a copy was made, and it is not the file's bytes.
    assert!(
        sent.reencode.is_some(),
        "a scaled picture is a copy: {sent:?}"
    );
    assert_ne!(sent.bytes, png, "a copy is not the file's bytes");
    assert_eq!(sent.original, Some(ImageSize::new(4000, 400)));
    assert_eq!(sent.sent.expect("size").longest_edge(), MAX_IMAGE_EDGE);
}

#[test]
fn a_jpeg_whose_pixels_are_sideways_reaches_the_wire_upright() {
    // 4000×1000 stored sideways with Orientation=6; a person sees 1000×4000.
    let upright = jpeg_rgb(4000, 1000);
    let sideways = jpeg_with_exif_orientation(&upright, 6);
    let sent = scale_image(&sideways).expect("the picture scales");
    let size = sent.sent.expect("size");
    assert!(
        size.height > size.width,
        "the EXIF tag turns the picture upright, so the copy is taller than it is wide: {size}"
    );
    assert_eq!(size.longest_edge(), MAX_IMAGE_EDGE);
    // The orientation was applied before scaling, so the recorded source size is the upright
    // one — that is the fact the durable record will carry, and it must not still say 4000×1000
    // in the stored order.
    assert_eq!(
        sent.original,
        Some(ImageSize::new(1000, 4000)),
        "the record names the picture as a person sees it, not as it is stored"
    );
    assert!(
        sent.reencode.is_some(),
        "a scaled picture is a copy: {sent:?}"
    );
    assert_eq!(sent.source_mime, "image/jpeg");
}
