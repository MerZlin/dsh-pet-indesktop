//! The PDF text layer, read so that a parser's limits come back as reasons instead of panics.
//!
//! `pdf-extract` 0.12 stops at every composite font whose `/Encoding` is a predefined CMap
//! *name* other than `Identity-H`/`Identity-V` — `PdfCIDFont::new` rejects the name with
//! `panic!("unsupported encoding {name}")` (`pdf-extract-0.12.1/src/lib.rs:986`). ReportLab's
//! CJK output is exactly that shape, so a nine-page report with a full text layer arrived at
//! `doc.read` as "the PDF extractor panicked on this file", and the caller had nothing to hand
//! back. The bytes were never the problem: `pymupdf` reads the same file as nine pages of
//! Chinese.
//!
//! Three things are fixed here, and the `catch_unwind` is none of them.
//!
//! * **A `Uni*-UCS2-H` / `Uni*-UTF16-H` font is normalised before the text is read.** In those
//!   CMaps the character codes *are* UTF-16 code units, so the font dictionary is rewritten
//!   once: the encoding name becomes `Identity-H`, and the font gains a `ToUnicode` map that
//!   says the code is the character. The operator stream, the glyphs and the page breaks are
//!   untouched; the parser simply stops being asked a question it cannot answer.
//! * **Every way this can still fail is named.** A truncated file, an encrypted one, one with
//!   no pages, one whose CMap this build cannot map, and a parser panic each carry their own
//!   cause. The panic payload — which the old code discarded into a `_` — is kept as the
//!   reason, so "unsupported encoding GB-EUC-H" reaches the caller instead of "panicked".
//! * **A `/Parent` chain that loops or is too deep is refused before the extractor climbs
//!   it.** `pdf_extract::get_inherited` walks `/Parent` recursively with neither a visited
//!   set nor a depth limit, so a page tree that points at itself (or a chain of tens of
//!   thousands of nodes) dies as a stack overflow — a process death `catch_unwind` cannot
//!   catch. `validate_page_parents` climbs the chain iteratively first and returns a reason
//!   (`cause: unreadable`) when it loops or exceeds the page-tree limit.
//!
//! The `catch_unwind` that remains wraps the parse and nothing else, for the reason the library
//! gives: its reading path has `panic!`, `unwrap`, `expect` and `todo!` on inputs it did not
//! anticipate, and a tool that may fail is not a tool that may take the process with it.
//! Nothing else in this module is allowed to panic.
//!
//! What this module cannot do, and does not pretend to: a CMap whose codes are not Unicode
//! (`GB-EUC-H`, `UniGB-UTF8-H`, `90ms-RKSJ-H`, …) needs the mapping table itself to become
//! text, and this build does not carry one. Those documents are refused by name rather than
//! half-read.

use std::collections::HashSet;
use std::fmt;

use lopdf::{Dictionary, Document, LoadOptions, Object, Stream};

use pdf_extract::{output_doc_page, OutputDev, PlainTextOutput};

/// Why a PDF's text could not be read.
///
/// The variants are the whole set: a caller that matches on the rendered message gets one of
/// five tags, and a new way to fail has to be added here rather than invented at a call site.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PdfTextError {
    /// The bytes are not a PDF this build can parse, or a page of it could not be read:
    /// truncated, garbage, a broken cross-reference table, a reference that points nowhere.
    Unreadable { detail: String },
    /// A composite font names a CMap whose codes this build cannot turn into characters.
    UnsupportedEncoding { encoding: String },
    /// The document is encrypted, so its text sits behind a password.
    Encrypted,
    /// The document declares no pages at all.
    NoPages,
    /// The extractor panicked; `message` is the payload it panicked with.
    ExtractorPanic { message: String },
}

impl PdfTextError {
    /// The stable token every message ends with, so a caller can match without parsing prose.
    fn tag(&self) -> &'static str {
        match self {
            PdfTextError::Unreadable { .. } => "unreadable",
            PdfTextError::UnsupportedEncoding { .. } => "unsupported-encoding",
            PdfTextError::Encrypted => "encrypted",
            PdfTextError::NoPages => "no-pages",
            PdfTextError::ExtractorPanic { .. } => "extractor-panic",
        }
    }
}

impl fmt::Display for PdfTextError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PdfTextError::Unreadable { detail } => {
                write!(formatter, "the PDF text could not be extracted: {detail}")?
            }
            PdfTextError::UnsupportedEncoding { encoding } => write!(
                formatter,
                "the PDF draws its text with the character encoding {encoding}, which this \
                 build cannot map to Unicode, so its text is not available through this tool"
            )?,
            PdfTextError::Encrypted => write!(
                formatter,
                "this PDF is encrypted, so its text cannot be read without the document's \
                 password; the empty text is the lock, not an empty page"
            )?,
            PdfTextError::NoPages => write!(
                formatter,
                "this PDF declares no pages, so there is no page whose text layer could be \
                 empty"
            )?,
            PdfTextError::ExtractorPanic { message } => write!(
                formatter,
                "the PDF's structure defeated the text extractor ({message}), so its text is \
                 not available through this tool"
            )?,
        }
        write!(formatter, " (cause: {})", self.tag())
    }
}

/// The text layer of one PDF, one entry per page, in page order.
///
/// The document is opened once and every page is read from that one opening: the same parse the
/// extractor would have done itself, so normalising a font costs no second pass over the file.
/// A page the extractor cannot read fails the read and says which page — an answer that quietly
/// stops at page four is the kind of silence this module exists to remove.
pub fn page_texts(bytes: &[u8]) -> Result<Vec<String>, PdfTextError> {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| read_pages(bytes))) {
        Ok(result) => result,
        Err(payload) => Err(classify_panic(payload.as_ref())),
    }
}

/// The whole text layer, pages separated by the form feed `doc.read` already splits on.
pub fn extract_text(bytes: &[u8]) -> Result<String, PdfTextError> {
    Ok(page_texts(bytes)?.join("\u{c}"))
}

fn read_pages(bytes: &[u8]) -> Result<Vec<String>, PdfTextError> {
    let mut document = open(bytes)?;
    validate_page_parents(&document)?;
    rewrite_cmap_fonts(&mut document);
    let pages: Vec<u32> = document.get_pages().keys().copied().collect();
    if pages.is_empty() {
        return Err(PdfTextError::NoPages);
    }
    let mut texts = Vec::with_capacity(pages.len());
    for page in pages {
        let mut text = String::new();
        {
            let mut output = PlainTextOutput::new(&mut text);
            read_one_page(&document, &mut output, page).map_err(|detail| {
                PdfTextError::Unreadable {
                    detail: format!("page {page}: {detail}"),
                }
            })?;
        }
        texts.push(text);
    }
    Ok(texts)
}

/// The deepest `/Parent` chain a page may climb.
///
/// `lopdf`'s own page-tree iterator stops at 256 levels (`PageTreeIter::PAGE_TREE_DEPTH_LIMIT`),
/// so a chain deeper than that is not a page tree any reader could have walked.
const MAX_PAGE_PARENT_DEPTH: usize = 256;

/// Refuses a page tree whose `/Parent` chain loops or is deeper than any real one.
///
/// `pdf_extract::get_inherited` climbs `/Parent` recursively, with neither a visited set nor a
/// depth limit, when a page dictionary does not carry `/Resources` or `/MediaBox` itself. A
/// page whose `/Parent` points at itself (or at an ancestor) therefore recurses until the
/// stack ends, and a stack overflow is a process death `catch_unwind` cannot turn into a
/// reason. The walk here is iterative, follows exactly what the extractor follows (only an
/// indirect `/Parent` reference), and is bounded, so every chain the extractor can walk has
/// already been proven finite and shallow.
fn validate_page_parents(document: &Document) -> Result<(), PdfTextError> {
    for page in document.get_pages().values() {
        let mut seen: HashSet<lopdf::ObjectId> = HashSet::new();
        seen.insert(*page);
        let mut current = *page;
        let mut depth = 0usize;
        while let Ok(dict) = document.get_dictionary(current) {
            let Ok(parent) = dict.get(b"Parent").and_then(Object::as_reference) else {
                break;
            };
            if !seen.insert(parent) {
                return Err(PdfTextError::Unreadable {
                    detail: format!(
                        "the page tree's /Parent chain loops back to object {parent:?}; a page \
                         tree that points at itself is refused instead of being climbed"
                    ),
                });
            }
            depth += 1;
            if depth > MAX_PAGE_PARENT_DEPTH {
                return Err(PdfTextError::Unreadable {
                    detail: format!(
                        "the page tree's /Parent chain is deeper than {MAX_PAGE_PARENT_DEPTH} \
                         levels; a page tree that deep is refused instead of being climbed"
                    ),
                });
            }
            current = parent;
        }
    }
    Ok(())
}

/// One page, with the extractor's own failure sentence rather than its `Debug` form.
fn read_one_page(
    document: &Document,
    output: &mut PlainTextOutput<&mut String>,
    page: u32,
) -> Result<(), String> {
    output_doc_page(document, output as &mut dyn OutputDev, page).map_err(|error| error.to_string())
}

/// Open the document, offering the empty password an owner-locked file needs.
///
/// An encrypted PDF is read by a different path in `lopdf`: objects are decrypted **while they
/// are parsed**, so a load with no password leaves the object graph empty and the document looks
/// page-less — which is how a locked file came to be answered as "no pages". Opening with the
/// empty password is the same rule the extractor applies, asked once at load time.
fn open(bytes: &[u8]) -> Result<Document, PdfTextError> {
    Document::load_mem_with_options(bytes, LoadOptions::with_password("")).map_err(|error| {
        match error {
            lopdf::Error::InvalidPassword | lopdf::Error::Decryption(_) => PdfTextError::Encrypted,
            other => PdfTextError::Unreadable {
                detail: other.to_string(),
            },
        }
    })
}

/// What the extractor panicked with, as the reason.
///
/// The two encodings the library rejects by `panic!`/`todo!` are classes of their own: the file
/// asked for a mapping this build does not carry, which is a fact about the file, not a defect
/// in the tool. Everything else is reported with the payload intact.
fn classify_panic(payload: &(dyn std::any::Any + Send)) -> PdfTextError {
    let message = panic_text(payload);
    if let Some(encoding) = message.strip_prefix("unsupported encoding ") {
        return PdfTextError::UnsupportedEncoding {
            encoding: encoding.trim().to_string(),
        };
    }
    if message.contains("unsupported ToUnicode name") {
        return PdfTextError::UnsupportedEncoding {
            encoding: message
                .split("unsupported ToUnicode name:")
                .nth(1)
                .unwrap_or(&message)
                .trim()
                .trim_matches('"')
                .to_string(),
        };
    }
    PdfTextError::ExtractorPanic { message }
}

/// A panic payload as one line of text.
fn panic_text(payload: &(dyn std::any::Any + Send)) -> String {
    let raw = payload
        .downcast_ref::<&'static str>()
        .map(|text| (*text).to_string())
        .or_else(|| payload.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "a panic with no message".to_string());
    let first = raw.lines().next().unwrap_or("").trim();
    if first.is_empty() {
        return "a panic with no message".to_string();
    }
    first.chars().take(300).collect()
}

// ---------------------------------------------------------------------------
// normalisation: make the encoding name a question the parser can answer
// ---------------------------------------------------------------------------

/// Spell every UCS-2/UTF-16 CMap font as `Identity-H` plus its own `ToUnicode` map.
///
/// Nothing here is conditional on a byte-level guess: the document is already open, so the
/// fonts are read from the object graph — including the ones that arrived inside an object
/// stream, where a scan of the raw file would never see the name.
fn rewrite_cmap_fonts(document: &mut Document) {
    for (id, encoding) in cmap_fonts(document) {
        if !is_utf16_cmap(&encoding) {
            continue;
        }
        let needs_map = match document.get_object(id) {
            Ok(Object::Dictionary(font)) => !font.has(b"ToUnicode"),
            _ => continue,
        };
        // The map is added before the font is borrowed mutably: `add_object` needs the whole
        // document, and a font dictionary is only one of its objects.
        let map = needs_map
            .then(|| document.add_object(Stream::new(Dictionary::new(), identity_to_unicode())));
        let Ok(Object::Dictionary(font)) = document.get_object_mut(id) else {
            continue;
        };
        font.set("Encoding", Object::Name(b"Identity-H".to_vec()));
        if let Some(map) = map {
            font.set("ToUnicode", Object::Reference(map));
        }
    }
}

/// Every Type0 font that names its encoding instead of embedding it, with the name.
fn cmap_fonts(document: &Document) -> Vec<(lopdf::ObjectId, Vec<u8>)> {
    let mut fonts = Vec::new();
    for (id, object) in &document.objects {
        let Object::Dictionary(dict) = object else {
            continue;
        };
        if dict.get(b"Subtype").and_then(Object::as_name).ok() != Some(b"Type0".as_slice()) {
            continue;
        }
        let Some(encoding) = dict.get(b"Encoding").ok() else {
            continue;
        };
        let name = match encoding {
            Object::Name(name) => Some(name.clone()),
            Object::Reference(target) => match document.get_object(*target) {
                Ok(Object::Name(name)) => Some(name.clone()),
                _ => None,
            },
            _ => None,
        };
        if let Some(name) = name {
            fonts.push((*id, name));
        }
    }
    fonts
}

/// Whether a CMap name says its codes are UTF-16 code units.
///
/// `UCS2` and `UTF16` orderings are the ones where the code *is* the character; every other
/// predefined CMap (`GB-EUC-H`, `UniGB-UTF8-H`, `90ms-RKSJ-H`, …) needs a table this build
/// does not carry, and is left alone so the parse fails with that name.
fn is_utf16_cmap(name: &[u8]) -> bool {
    let upper = String::from_utf8_lossy(name).to_ascii_uppercase();
    upper.contains("UCS2") || upper.contains("UTF16")
}

/// A `ToUnicode` map for a `UCS2`/`UTF16` font: every code is its own character.
///
/// The surrogate range is left out on both sides — a lone surrogate is not a character, and the
/// parser's own conversion of the destination strings would refuse it. Two `bfrange` entries
/// cover the rest of the BMP, which is what a 2-byte code space can address; characters
/// outside it arrive as surrogate pairs and are not recovered here.
fn identity_to_unicode() -> Vec<u8> {
    String::from(
        "/CIDInit /ProcSet findresource begin\n\
         12 dict begin\n\
         begincmap\n\
         /CMapName /Adobe-Identity-UCS def\n\
         /CMapType 2 def\n\
         1 begincodespacerange\n\
         <0000> <ffff>\n\
         endcodespacerange\n\
         2 beginbfrange\n\
         <0000> <d7ff> <0000>\n\
         <e000> <ffff> <e000>\n\
         endbfrange\n\
         endcmap\n\
         CMapName currentdict /CMap defineresource pop\n\
         end\n\
         end\n",
    )
    .into_bytes()
}
