//! The PDF text layer of a document that names its own character encoding.
//!
//! `pdf-extract` 0.12 stops at every composite font whose `/Encoding` is a predefined CMap
//! *name* other than `Identity-H`/`Identity-V`:
//!
//! ```text
//! thread 'main' panicked at pdf-extract-0.12.1/src/lib.rs:986:21:
//! unsupported encoding UniGB-UCS2-H
//! ```
//!
//! ReportLab's CJK output is exactly that shape, so a nine-page report with a full text
//! layer came back as "the PDF extractor panicked on this file" and `doc.read` had nothing
//! to hand a caller. The bytes were fine: the same file reads as nine pages of Chinese in
//! any other reader.
//!
//! These cases pin the three answers that matter:
//!
//! * a `Uni*-UCS2-H` / `Uni*-UTF16-H` document yields its own characters and its own pages;
//! * an input the extractor cannot read — truncated, garbage, encrypted, page-less, or
//!   written in a CMap this build cannot map — comes back as a **reason with a cause tag**,
//!   never as a panic and never as "the text layer is empty";
//! * an ordinary single-byte PDF still reads.
//!
//! The fixtures are built here rather than borrowed, because the shape under test is a
//! font dictionary, not a file: every byte of it is visible in this file.

use pet_tools::{read_document, DocumentText};

/// A two-byte code unit per character, big-endian, as `Uni*-UCS2-H` text is written.
fn ucs2_hex(text: &str) -> String {
    text.encode_utf16()
        .map(|unit| format!("{unit:04X}"))
        .collect()
}

/// The bytes of a PDF whose pages each draw one string in a `UniGB-UCS2-H` composite font.
///
/// The font dictionary is the one ReportLab writes: a Type0 font whose descendant is
/// `/CIDFontType0 /STSong-Light` with `/CIDSystemInfo (Adobe, GB1)`. What the extractor trips
/// on is only the `/Encoding` name; everything else here is what a real file carries.
fn ucs2_cmap_pdf(page_texts: &[&str]) -> Vec<u8> {
    let mut objects: Vec<String> = Vec::new();
    objects.push("<< /Type /Catalog /Pages 2 0 R >>".to_string());
    let kids: Vec<String> = (0..page_texts.len())
        .map(|page| format!("{} 0 R", 3 + page * 2))
        .collect();
    objects.push(format!(
        "<< /Type /Pages /Kids [{}] /Count {} >>",
        kids.join(" "),
        page_texts.len()
    ));
    let font = 3 + page_texts.len() * 2;
    for (page, text) in page_texts.iter().enumerate() {
        let content = format!("BT /F2 12 Tf 10 100 Td <{}> Tj ET\n", ucs2_hex(text));
        objects.push(format!(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {} 0 R \
             /Resources << /Font << /F2 {font} 0 R >> >> >>",
            3 + page * 2 + 1
        ));
        objects.push(format!(
            "<< /Length {} >>\nstream\n{content}endstream",
            content.len()
        ));
    }
    objects.push(
        "<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H \
         /DescendantFonts [{descendant} 0 R] /Name /F2 >>"
            .replace("{descendant}", &(font + 1).to_string()),
    );
    objects.push(
        "<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light \
         /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 0 >> /DW 1000 \
         /FontDescriptor {descriptor} 0 R /W [1 [500 500 500 500]] >>"
            .replace("{descriptor}", &(font + 2).to_string()),
    );
    objects.push(
        "<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 \
         /FontBBox [-25 -254 1000 880] /ItalicAngle 0 /Ascent 752 /Descent -271 \
         /CapHeight 737 /StemV 58 >>"
            .to_string(),
    );
    assemble(objects)
}

/// The same document shape with `/Encoding` naming a CMap this build cannot map to Unicode.
///
/// The codes are not Unicode code points, so normalising it would invent characters. It is
/// here to pin what happens instead: a reason that names the encoding.
fn unsupported_cmap_pdf(encoding: &str) -> Vec<u8> {
    let mut objects: Vec<String> = Vec::new();
    objects.push("<< /Type /Catalog /Pages 2 0 R >>".to_string());
    objects.push("<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string());
    let content = "BT /F2 12 Tf 10 100 Td <b1b2b3b4> Tj ET\n";
    objects.push(
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R \
         /Resources << /Font << /F2 5 0 R >> >> >>"
            .to_string(),
    );
    objects.push(format!(
        "<< /Length {} >>\nstream\n{content}endstream",
        content.len()
    ));
    objects.push(format!(
        "<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /{encoding} \
         /DescendantFonts [6 0 R] /Name /F2 >>"
    ));
    objects.push(
        "<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light \
         /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 0 >> /DW 1000 \
         /FontDescriptor 7 0 R /W [1 [500 500 500 500]] >>"
            .to_string(),
    );
    objects.push(
        "<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 \
         /FontBBox [-25 -254 1000 880] /ItalicAngle 0 /Ascent 752 /Descent -271 \
         /CapHeight 737 /StemV 58 >>"
            .to_string(),
    );
    assemble(objects)
}

/// A single-byte Helvetica document: the ordinary case that must not regress.
fn ordinary_pdf(text: &str) -> Vec<u8> {
    let content = format!("BT /F1 12 Tf 10 100 Td ({text}) Tj ET\n");
    let objects = vec![
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string(),
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R \
         /Resources << /Font << /F1 5 0 R >> >> >>"
            .to_string(),
        format!(
            "<< /Length {} >>\nstream\n{content}endstream",
            content.len()
        ),
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica \
         /Encoding /WinAnsiEncoding >>"
            .to_string(),
    ];
    assemble(objects)
}

/// A document that declares no pages at all.
fn page_less_pdf() -> Vec<u8> {
    assemble(vec![
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        "<< /Type /Pages /Kids [] /Count 0 >>".to_string(),
    ])
}

fn assemble(objects: Vec<String>) -> Vec<u8> {
    let mut pdf = String::from("%PDF-1.4\n");
    let mut offsets = Vec::new();
    for (index, body) in objects.iter().enumerate() {
        offsets.push(pdf.len());
        pdf.push_str(&format!("{} 0 obj\n{body}\nendobj\n", index + 1));
    }
    let xref_at = pdf.len();
    pdf.push_str(&format!("xref\n0 {}\n", objects.len() + 1));
    pdf.push_str("0000000000 65535 f \n");
    for offset in &offsets {
        pdf.push_str(&format!("{offset:010} 00000 n \n"));
    }
    pdf.push_str(&format!(
        "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n",
        objects.len() + 1
    ));
    pdf.into_bytes()
}

fn read(bytes: &[u8]) -> Result<DocumentText, String> {
    read_document(bytes, "pdf")
}

/// The defect: a document whose characters are Unicode code points, in a CMap the extractor
/// refuses by name.
#[test]
fn a_ucs2_cmap_pdf_yields_its_own_characters() {
    let pdf = ucs2_cmap_pdf(&["2026 中文调研报告", "第二页：冷链物流"]);
    let document = read(&pdf).expect("a two-page document with a text layer is readable");
    assert_eq!(document.format, "pdf");
    assert!(
        document.text.contains("2026 中文调研报告"),
        "the first page's own characters, not an empty string and not mojibake: {:?}",
        document.text
    );
    assert_eq!(
        document.pages.len(),
        2,
        "the page breaks the extractor wrote must survive: {:?}",
        document.pages
    );
    assert!(
        document.pages[1].contains("第二页：冷链物流"),
        "the second page keeps its own text: {:?}",
        document.pages[1]
    );
}

/// An ordinary single-byte PDF is unaffected by the normalization path.
#[test]
fn an_ordinary_pdf_still_reads() {
    let document = read(&ordinary_pdf("a plain page of text")).expect("a plain PDF reads");
    assert!(document.text.contains("a plain page of text"));
    assert_eq!(document.pages.len(), 1);
}

/// A page whose `/Parent` is the page object itself, carrying neither `/Resources` nor
/// `/MediaBox`.
///
/// `pdf_extract::get_inherited` follows `/Parent` recursively with no visited set and no depth
/// limit. This 390-byte document used to kill `pet-harness.exe document-worker` with
/// `STATUS_STACK_OVERFLOW` (0xC00000FD) — a process death `catch_unwind` cannot intercept.
fn cyclic_parent_pdf() -> Vec<u8> {
    assemble(vec![
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string(),
        "<< /Type /Page /Parent 3 0 R /Contents 4 0 R >>".to_string(),
        "<< /Length 0 >>\nstream\n\nendstream".to_string(),
    ])
}

/// A page whose `/Parent` chain has `links` edges up to the `/Pages` root.
///
/// `links == 1` is the ordinary one-page document. The root carries the `/MediaBox` and
/// `/Resources` the extractor looks for, so a deep chain fails only on its depth.
fn parent_chain_pdf(links: usize) -> Vec<u8> {
    let page_parent = if links == 1 { 2 } else { 5 };
    let mut objects = vec![
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        "<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 595 842] /Resources << >> >>"
            .to_string(),
        format!("<< /Type /Page /Parent {page_parent} 0 R /Contents 4 0 R >>"),
        "<< /Length 0 >>\nstream\n\nendstream".to_string(),
    ];
    let intermediates = links.saturating_sub(1);
    for index in 0..intermediates {
        let id = 5 + index;
        let parent = if index + 1 == intermediates {
            2
        } else {
            id + 1
        };
        objects.push(format!("<< /Type /Pages /Parent {parent} 0 R >>"));
    }
    assemble(objects)
}

/// The defect: a `/Parent` cycle must come back as a structured refusal, not as a stack
/// overflow that takes the whole process with it.
#[test]
fn a_cyclic_page_parent_is_refused_instead_of_overflowing_the_stack() {
    let error = read(&cyclic_parent_pdf())
        .err()
        .expect("a page tree that points at itself is not a readable document");
    assert!(
        error.contains("cause: unreadable"),
        "the refusal names its kind: {error}"
    );
    assert!(
        error.contains("/Parent") && error.contains("loops back"),
        "the refusal says what is wrong with the page tree: {error}"
    );
}

/// The same defect in its finite form: a chain longer than any page tree is refused before the
/// recursive climb, even though the chain does carry the inherited attributes.
#[test]
fn a_page_parent_chain_deeper_than_the_page_tree_limit_is_refused() {
    let error = read(&parent_chain_pdf(257))
        .err()
        .expect("a 257-deep /Parent chain is refused");
    assert!(
        error.contains("cause: unreadable"),
        "the refusal names its kind: {error}"
    );
    assert!(
        error.contains("deeper than 256"),
        "the refusal names the bound: {error}"
    );
}

/// A chain at the limit is still a document, so the guard refuses loops and runaway depth
/// without refusing the deepest tree `lopdf` itself allows.
#[test]
fn a_page_parent_chain_within_the_limit_still_reads() {
    let document =
        read(&parent_chain_pdf(256)).expect("a 256-link /Parent chain is still readable");
    assert_eq!(document.format, "pdf");
    assert_eq!(document.pages.len(), 1);
}

/// Truncated bytes: the parser reports an error, and the answer says which kind.
#[test]
fn a_truncated_pdf_returns_a_reason() {
    let full = ucs2_cmap_pdf(&["2026 中文调研报告"]);
    let cut = &full[..full.len() / 3];
    let error = read(cut)
        .err()
        .expect("a file cut in the middle is not a readable document");
    assert!(
        error.contains("cause: unreadable"),
        "the reason names the kind of failure: {error}"
    );
}

/// A file that is not a PDF at all, including the empty one.
#[test]
fn a_garbage_input_returns_a_reason() {
    for bytes in [&b""[..], &b"not a pdf at all"[..], &b"%PDF-1.4\n"[..]] {
        let error = read(bytes)
            .err()
            .expect("garbage is not a readable document");
        assert!(
            error.contains("cause: "),
            "every refusal carries a cause: {error}"
        );
    }
}

/// An encrypted document must not be reported as an empty one: its text exists, it is just
/// behind a password. `doc.read` used to answer `empty_page` for these.
///
/// The fixture is a one-page AES-256 document with the user password `secret`, written by
/// `pymupdf`; it inlines its `/Encrypt` dictionary, which is the shape that used to slip past
/// the extractor's own encryption check.
#[test]
fn an_encrypted_pdf_returns_a_reason() {
    let bytes = include_bytes!("fixtures/encrypted.pdf");
    let error = read(bytes)
        .err()
        .expect("a document behind a password is not readable");
    assert!(
        error.contains("cause: encrypted"),
        "the reason is the encryption, not an empty page: {error}"
    );
}

/// The boundary this build actually has, stated instead of hidden: `lopdf` 0.42 refuses the
/// password of every encrypted document this repository has a fixture for — including the
/// correct one, and including an owner lock that any reader opens with no password at all.
/// Reading those files is a separate capability; what matters here is that the answer is
/// `encrypted` and not "this page's text layer is empty", which is what the tool used to say.
#[test]
fn an_owner_locked_pdf_is_reported_as_encrypted_not_as_empty() {
    let bytes = include_bytes!("fixtures/owner-locked.pdf");
    let error = read(bytes)
        .err()
        .expect("this build cannot open an encrypted PDF");
    assert!(
        error.contains("cause: encrypted"),
        "the reason is the lock, never an empty page: {error}"
    );
}

/// A document with no pages has no text layer to be empty.
#[test]
fn a_pdf_with_no_pages_returns_a_reason() {
    let error = read(&page_less_pdf())
        .err()
        .expect("a page-less document is not readable");
    assert!(
        error.contains("cause: no-pages"),
        "the reason is the page count: {error}"
    );
}

/// A CMap this build cannot map is refused by name — the extractor's own panic message,
/// kept as the reason instead of being thrown away.
#[test]
fn an_unmappable_cmap_is_named_in_the_reason() {
    let error = read(&unsupported_cmap_pdf("GB-EUC-H"))
        .err()
        .expect("codes are not Unicode here");
    assert!(
        error.contains("cause: unsupported-encoding"),
        "the reason names the class: {error}"
    );
    assert!(
        error.contains("GB-EUC-H"),
        "the reason names the encoding the file asked for: {error}"
    );
}

/// Whatever the bytes are, the reader answers. This is the property the panic broke: a tool
/// call may fail, but it may not take the process with it.
#[test]
fn no_input_makes_the_reader_panic() {
    let ucs2 = ucs2_cmap_pdf(&["2026 中文调研报告", "第二页：冷链物流"]);
    let mut cases: Vec<Vec<u8>> = vec![
        Vec::new(),
        b"%PDF-1.4\n".to_vec(),
        b"<<>>".to_vec(),
        page_less_pdf(),
        unsupported_cmap_pdf("GB-EUC-H"),
        unsupported_cmap_pdf("UniGB-UTF8-H"),
        ordinary_pdf(""),
    ];
    // Every prefix of a real document: the truncation points a download leaves behind.
    for cut in (0..ucs2.len()).step_by(97) {
        cases.push(ucs2[..cut].to_vec());
    }
    // A page tree that claims a page it does not have.
    cases.push(assemble(vec![
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        "<< /Type /Pages /Kids [9 0 R] /Count 1 >>".to_string(),
    ]));

    for (index, bytes) in cases.iter().enumerate() {
        match read(bytes) {
            Ok(document) => {
                assert_eq!(document.format, "pdf", "case {index}");
            }
            Err(error) => {
                assert!(
                    error.contains("cause: "),
                    "case {index} refused without a cause: {error}"
                );
            }
        }
    }
}

/// The classification the caller sees is stable enough to match on.
#[test]
fn every_cause_is_one_of_the_named_ones() {
    let cases: Vec<Vec<u8>> = vec![
        b"not a pdf".to_vec(),
        page_less_pdf(),
        unsupported_cmap_pdf("GB-EUC-H"),
        include_bytes!("fixtures/encrypted.pdf").to_vec(),
    ];
    let known = [
        "cause: unreadable",
        "cause: no-pages",
        "cause: unsupported-encoding",
        "cause: encrypted",
        "cause: extractor-panic",
    ];
    for bytes in cases {
        let error = read(&bytes)
            .err()
            .expect("none of these is a readable document");
        assert!(
            known.iter().any(|cause| error.contains(cause)),
            "unknown cause in {error}"
        );
    }
}
