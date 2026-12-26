//! `doc.read` and `doc.replace`: Word documents as documents, not as bytes.
//!
//! A `.docx` is an OPC package: a zip whose visible text lives in
//! `word/document.xml`, surrounded by styles, media, relationships, settings and
//! numbering. Two consequences drive this module:
//!
//! * reading the file as bytes tells a model nothing, so `doc.read` parses the
//!   document part and reports paragraphs and tables;
//! * rewriting the file by regenerating it destroys everything the generator
//!   does not know about, so `doc.replace` edits the document part in place and
//!   copies every other entry through untouched (compressed bytes included).
//!
//! The hard part is that Word splits one sentence into several `<w:r>` runs
//! whenever formatting, proofing language or a past edit forces it. A
//! replacement that only looks inside one `<w:t>` cannot see the sentence at
//! all. See [`replace_in_document_xml`] for the choice made here.

use std::collections::BTreeMap;
use std::io::{Cursor, Read, Write};
use std::path::Path;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use quick_xml::events::Event;
use quick_xml::Reader;
use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, MismatchClass, PreparedCall, RecheckOutcome, Tool, ToolContext,
    ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::doc_worker::{DocumentReply, DocumentRequest, DocumentWorker, WorkerCapabilities};
use crate::read_ledger;
use crate::{
    absolute_argument, build_prepared, ensure_inside_workspace, observe_file, operation_id,
    write_atomically_checked, ConditionalWriteError, DELIVERED_TOOL_TEXT_CHARS,
};

pub const DOC_READ_VERSION: &str = "1";
pub const DOC_REPLACE_VERSION: &str = "1";

/// The part that holds the body text of a Word document.
const DOCUMENT_PART: &str = "word/document.xml";
/// Default page size for `doc.read`'s text, in characters.
///
/// It is also the ceiling for one page: a caller that wants less asks for less with
/// `maxChars`. The reason it is a *page* and not "the whole document" is the context
/// layer: one tool text is clamped at the delivery ceiling
/// ([`DELIVERED_TOOL_TEXT_CHARS`]), so a 23 000 character report arrived cut off in the
/// middle of its own JSON envelope and the model refused to edit a document whose tail it
/// had never read.
///
/// Paging is therefore bounded by that ceiling as well as by this budget, and the reason is
/// the cursor: `nextStartChar` may only ever point at text the model has actually seen, so a
/// page that overflows the ceiling is page text the model was handed a pointer into and never
/// received. The paging loop in [`DocRead::execute`] shrinks the page until the delivered
/// envelope fits both ceilings.
const MAX_TEXT_CHARS: usize = 96 * 1024;

// ---------------------------------------------------------------------------
// document model
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq)]
enum Block {
    Paragraph(String),
    Table(Vec<Vec<String>>),
}

#[derive(Clone, Debug, Default)]
struct Document {
    blocks: Vec<Block>,
    paragraphs: usize,
    tables: usize,
}

impl Document {
    fn text(&self) -> String {
        let mut lines: Vec<String> = Vec::new();
        for block in &self.blocks {
            match block {
                Block::Paragraph(text) => lines.push(text.clone()),
                Block::Table(rows) => {
                    for row in rows {
                        lines.push(format!("| {} |", row.join(" | ")));
                    }
                }
            }
        }
        lines.join("\n")
    }
}

fn local(name: &str) -> String {
    let text = name.to_string();
    match text.rsplit_once(':') {
        Some((_, name)) => name.to_string(),
        None => text,
    }
}

fn reference_text(event: &quick_xml::events::BytesRef<'_>) -> String {
    if let Ok(Some(character)) = event.resolve_char_ref() {
        return character.to_string();
    }
    match event.as_ref() {
        "amp" => "&".to_string(),
        "lt" => "<".to_string(),
        "gt" => ">".to_string(),
        "quot" => "\"".to_string(),
        "apos" => "'".to_string(),
        other => format!("&{other};"),
    }
}

/// Parses `word/document.xml` into paragraphs and tables.
///
/// Text of every run is joined inside its paragraph — that is the whole point:
/// what a reader sees as one sentence must reach the model as one sentence.
/// Tables keep their row/cell structure. A table nested inside a cell is not
/// modelled separately; its text lands in the cell, which is lossy but never
/// silently drops content.
fn parse_document(xml: &str) -> Result<Document, String> {
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);
    let mut document = Document::default();
    let mut paragraph: Option<String> = None;
    let mut table_depth = 0usize;
    let mut rows: Vec<Vec<String>> = Vec::new();
    let mut row: Vec<String> = Vec::new();
    let mut cell: Option<String> = None;

    loop {
        let event = reader
            .read_event()
            .map_err(|error| format!("word/document.xml could not be parsed: {error}"))?;
        match event {
            Event::Eof => break,
            Event::Start(start) => match local(start.local_name().as_ref()).as_str() {
                "p" => paragraph = Some(String::new()),
                "tbl" => {
                    table_depth += 1;
                    if table_depth == 1 {
                        rows.clear();
                    }
                }
                "tr" if table_depth == 1 => row.clear(),
                "tc" if table_depth == 1 => cell = Some(String::new()),
                _ => {}
            },
            Event::Empty(empty) => match local(empty.local_name().as_ref()).as_str() {
                "tab" => push_text(&mut paragraph, &mut cell, "\t"),
                "br" => push_text(&mut paragraph, &mut cell, "\n"),
                _ => {}
            },
            Event::Text(text) => {
                let content = text.xml10_content().to_string();
                push_text(&mut paragraph, &mut cell, &content);
            }
            Event::CData(data) => {
                let content = data.as_ref().to_string();
                push_text(&mut paragraph, &mut cell, &content);
            }
            Event::GeneralRef(reference) => {
                let content = reference_text(&reference);
                push_text(&mut paragraph, &mut cell, &content);
            }
            Event::End(end) => match local(end.local_name().as_ref()).as_str() {
                "p" => {
                    if let Some(text) = paragraph.take() {
                        match cell.as_mut() {
                            Some(cell) => {
                                if !cell.is_empty() {
                                    cell.push('\n');
                                }
                                cell.push_str(&text);
                            }
                            None => {
                                document.paragraphs += 1;
                                document.blocks.push(Block::Paragraph(text));
                            }
                        }
                    }
                }
                "tc" if table_depth == 1 => {
                    row.push(cell.take().unwrap_or_default());
                }
                "tr" if table_depth == 1 => {
                    rows.push(std::mem::take(&mut row));
                }
                "tbl" => {
                    if table_depth == 1 {
                        document.tables += 1;
                        document
                            .blocks
                            .push(Block::Table(std::mem::take(&mut rows)));
                    }
                    table_depth = table_depth.saturating_sub(1);
                }
                _ => {}
            },
            _ => {}
        }
    }
    Ok(document)
}

fn push_text(paragraph: &mut Option<String>, cell: &mut Option<String>, text: &str) {
    if let Some(paragraph) = paragraph.as_mut() {
        paragraph.push_str(text);
    } else if let Some(cell) = cell.as_mut() {
        cell.push_str(text);
    }
}

// ---------------------------------------------------------------------------
// package access
// ---------------------------------------------------------------------------

/// The visible text of a `.docx` package, read through the same parser `doc.read` uses.
///
/// This exists for the artifacts verifier: an independent process has to decide whether
/// a package is readable and whether its body holds text, and it must decide that with
/// the parser this product already ships rather than with a second, weaker one that
/// could call a document fine that `doc.read` cannot open. The caller passes the bytes
/// it has already digested, so the text and the digest describe the same read.
pub fn docx_body_text(package: &[u8]) -> Result<String, String> {
    let part = read_part(package, DOCUMENT_PART)?;
    let xml = String::from_utf8(part)
        .map_err(|error| format!("{DOCUMENT_PART} is not valid UTF-8: {error}"))?;
    Ok(parse_document(&xml)?.text())
}

/// What the readers in this file establish about a document, independent of paging.
///
/// One entry point for both the in-process read and the `document-worker` subcommand
/// (W14-D3): the child must run **these** readers, not a second implementation that would drift.
/// `paragraphs`/`tables` stay `None` for a PDF, where the answer has never claimed structure.
pub struct DocumentText {
    pub format: &'static str,
    pub structured: bool,
    pub text: String,
    pub paragraphs: usize,
    pub tables: usize,
    /// The pages a PDF's text stream carries, in order. A text stream marks page breaks with a
    /// form feed; a format without that notion reports one page.
    pub pages: Vec<String>,
}

/// Reads one document from bytes.
///
/// Only the two formats that reach the long-parse path: a PDF through `pdf_extract`, a `.docx`
/// through the OOXML reader above. Anything else is refused by the caller before it gets here.
pub fn read_document(bytes: &[u8], format: &str) -> Result<DocumentText, String> {
    match format {
        "pdf" => {
            // One reader for both callers (W14-D3): the worker subcommand and the in-process
            // fallback must not drift into two different answers about the same bytes.
            let pages = crate::pdf_text::page_texts(bytes).map_err(|error| error.to_string())?;
            // The joined text keeps the form feed between pages, which is what the paging below
            // counts its characters over; `pages` is the same text split, so the two can never
            // disagree about where a page ends.
            let text = pages.join("\u{c}");
            Ok(DocumentText {
                format: "pdf",
                structured: false,
                text,
                paragraphs: 0,
                tables: 0,
                pages,
            })
        }
        "docx" => {
            let part = read_part(bytes, DOCUMENT_PART)?;
            let xml = String::from_utf8(part)
                .map_err(|error| format!("{DOCUMENT_PART} is not valid UTF-8: {error}"))?;
            let document = parse_document(&xml)?;
            let text = document.text();
            Ok(DocumentText {
                format: "docx",
                structured: true,
                text: text.clone(),
                paragraphs: document.paragraphs,
                tables: document.tables,
                pages: vec![text],
            })
        }
        other => Err(format!(
            "{other} is not a format the document readers take (pdf, docx)"
        )),
    }
}

fn read_part(package: &[u8], part: &str) -> Result<Vec<u8>, String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(package.to_vec()))
        .map_err(|error| format!("the .docx package could not be opened as a zip: {error}"))?;
    // Both numbers come from the zip directory and cost nothing to check. A package whose
    // entries *declare* more than a document could hold is refused before anything is
    // decompressed: the output budget bounds the answer, and this bounds the work.
    let mut declared_total = 0u64;
    for index in 0..archive.len() {
        if let Ok(entry) = archive.by_index(index) {
            declared_total += entry.size();
        }
    }
    if declared_total > DOCX_TOTAL_LIMIT_BYTES {
        return Err(format!(
            "the package declares {declared_total} byte(s) of content across its entries; \
             this tool expands at most {DOCX_TOTAL_LIMIT_BYTES} byte(s). A package this \
             large is not a document it can hold in memory, and a zip that claims more than \
             it holds is not opened at all."
        ));
    }
    let entry = archive
        .by_name(part)
        .map_err(|error| format!("the .docx package has no {part}: {error}"))?;
    let declared = entry.size();
    if declared > DOCX_PART_LIMIT_BYTES {
        return Err(format!(
            "{part} expands to {declared} byte(s); this tool reads at most \
             {DOCX_PART_LIMIT_BYTES} byte(s) from one part of a package. Nothing was \
             decompressed."
        ));
    }
    // The declared size can lie, so the read is bounded too: `read_to_end` on a part whose
    // header understates it would spend the memory the header promised not to need.
    let mut bytes = Vec::new();
    let mut bounded = entry.take(DOCX_PART_LIMIT_BYTES + 1);
    bounded
        .read_to_end(&mut bytes)
        .map_err(|error| format!("{part} could not be read: {error}"))?;
    if bytes.len() as u64 > DOCX_PART_LIMIT_BYTES {
        return Err(format!(
            "{part} expands past the {DOCX_PART_LIMIT_BYTES} byte(s) this tool reads from \
             one part of a package, whatever its header said. Nothing was parsed."
        ));
    }
    Ok(bytes)
}

/// The most one part of a package may expand to.
///
/// `word/document.xml` for a very long document is a few megabytes; a part past this
/// ceiling is a decompression bomb or a package this tool has no business holding.
const DOCX_PART_LIMIT_BYTES: u64 = 32 * 1024 * 1024;

/// The most a package may declare across all of its entries.
///
/// A per-part ceiling alone leaves a package of many large parts unbounded; this is the
/// ceiling for the whole archive, read out of its own directory before anything expands.
const DOCX_TOTAL_LIMIT_BYTES: u64 = 512 * 1024 * 1024;

/// The most a document file may be before a parser is handed it.
///
/// The output budget bounds the *answer*. Parsing is proportional to the input and the
/// parsers this crate uses cannot be stopped once started, so the input has its own
/// ceiling — a refusal the caller can act on beats a turn spent inside a parser.
const DOC_INPUT_LIMIT_BYTES: u64 = 64 * 1024 * 1024;

/// Why a document could not be read into the parse path.
enum InputError {
    /// The file could not be read at all.
    Io(String),
    /// The file is larger than [`DOC_INPUT_LIMIT_BYTES`].
    TooLarge(String),
}

impl InputError {
    fn message(&self) -> &str {
        match self {
            InputError::Io(message) | InputError::TooLarge(message) => message,
        }
    }

    fn class(&self) -> ErrorClass {
        match self {
            InputError::Io(_) => ErrorClass::ExternalError,
            InputError::TooLarge(_) => ErrorClass::ResourceExhausted,
        }
    }
}

/// Reads a document (or an image) from disk, refusing one larger than the parse input
/// ceiling.
fn read_input(path: &str) -> Result<Vec<u8>, InputError> {
    let unreadable =
        |error: std::io::Error| InputError::Io(format!("{path} could not be read: {error}"));
    let meta = std::fs::metadata(path).map_err(unreadable)?;
    if meta.len() > DOC_INPUT_LIMIT_BYTES {
        return Err(InputError::TooLarge(format!(
            "{path} is {} byte(s); this tool reads at most {DOC_INPUT_LIMIT_BYTES} byte(s), \
             because the file is parsed inside this process and a parse that has started \
             cannot be stopped. Split the document, or take the part you need another way.",
            meta.len()
        )));
    }
    std::fs::read(path).map_err(unreadable)
}

/// CRC, compressed size and uncompressed size of every entry, used to prove that
/// the parts which were not replaced came through byte for byte.
#[derive(Clone, Debug, PartialEq, Eq)]
struct EntryStamp {
    crc: u32,
    compressed: u64,
    size: u64,
}

fn entry_stamps(package: &[u8]) -> Result<BTreeMap<String, EntryStamp>, String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(package.to_vec()))
        .map_err(|error| format!("the package could not be opened as a zip: {error}"))?;
    let mut stamps = BTreeMap::new();
    for index in 0..archive.len() {
        let entry = archive
            .by_index(index)
            .map_err(|error| format!("package entry {index} could not be read: {error}"))?;
        let name = entry
            .name()
            .map_err(|error| format!("package entry {index} has an unreadable name: {error}"))?
            .to_string();
        stamps.insert(
            name,
            EntryStamp {
                crc: entry.crc32(),
                compressed: entry.compressed_size(),
                size: entry.size(),
            },
        );
    }
    Ok(stamps)
}

/// Rewrites the package with new bytes for the named parts and the listed new parts, and
/// every other entry copied through raw (still compressed), so untouched parts keep their
/// exact bytes.
fn rebuild_package(
    package: &[u8],
    replacements: &BTreeMap<String, Vec<u8>>,
    added: &[(String, Vec<u8>)],
) -> Result<Vec<u8>, String> {
    use zip::write::SimpleFileOptions;
    let mut archive = zip::ZipArchive::new(Cursor::new(package.to_vec()))
        .map_err(|error| format!("the package could not be opened as a zip: {error}"))?;
    let mut writer = zip::ZipWriter::new(Cursor::new(Vec::new()));
    for index in 0..archive.len() {
        let entry = archive
            .by_index(index)
            .map_err(|error| format!("package entry {index} could not be read: {error}"))?;
        let name = entry
            .name()
            .map_err(|error| format!("package entry {index} has an unreadable name: {error}"))?
            .to_string();
        match replacements.get(&name) {
            Some(new_bytes) => {
                let mut options =
                    SimpleFileOptions::default().compression_method(entry.compression());
                if let Some(time) = entry.last_modified() {
                    options = options.last_modified_time(time);
                }
                if let Some(mode) = entry.unix_mode() {
                    options = options.unix_permissions(mode);
                }
                writer
                    .start_file(name.clone(), options)
                    .map_err(|error| format!("{name} could not be added: {error}"))?;
                writer
                    .write_all(new_bytes)
                    .map_err(|error| format!("{name} could not be written: {error}"))?;
            }
            None => {
                writer
                    .raw_copy_file(entry)
                    .map_err(|error| format!("{name} could not be copied: {error}"))?;
            }
        }
    }
    for (name, bytes) in added {
        let options =
            SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated);
        writer
            .start_file(name.clone(), options)
            .map_err(|error| format!("{name} could not be added: {error}"))?;
        writer
            .write_all(bytes)
            .map_err(|error| format!("{name} could not be written: {error}"))?;
    }
    let cursor = writer
        .finish()
        .map_err(|error| format!("the package could not be finished: {error}"))?;
    Ok(cursor.into_inner())
}

// ---------------------------------------------------------------------------
// document.xml text replacement
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct Tag {
    start: usize,
    end: usize,
    name: String,
    closing: bool,
    self_closing: bool,
}

fn scan_tags(xml: &str) -> Vec<Tag> {
    let bytes = xml.as_bytes();
    let mut tags = Vec::new();
    let mut index = 0usize;
    while index < bytes.len() {
        let Some(offset) = xml[index..].find('<') else {
            break;
        };
        let start = index + offset;
        if xml[start..].starts_with("<!--") {
            index = xml[start..]
                .find("-->")
                .map(|end| start + end + 3)
                .unwrap_or(bytes.len());
            continue;
        }
        if xml[start..].starts_with("<![CDATA[") {
            index = xml[start..]
                .find("]]>")
                .map(|end| start + end + 3)
                .unwrap_or(bytes.len());
            continue;
        }
        if xml[start..].starts_with("<?") {
            index = xml[start..]
                .find("?>")
                .map(|end| start + end + 2)
                .unwrap_or(bytes.len());
            continue;
        }
        let mut cursor = start + 1;
        let mut quote: Option<u8> = None;
        while cursor < bytes.len() {
            let byte = bytes[cursor];
            match quote {
                Some(open) if byte == open => quote = None,
                Some(_) => {}
                None if byte == b'"' || byte == b'\'' => quote = Some(byte),
                None if byte == b'>' => break,
                None => {}
            }
            cursor += 1;
        }
        if cursor >= bytes.len() {
            break;
        }
        let inner = &xml[start + 1..cursor];
        let closing = inner.starts_with('/');
        let self_closing = inner.ends_with('/');
        let body = inner
            .trim_start_matches('/')
            .trim_end_matches('/')
            .trim_end();
        let name_end = body
            .find(|character: char| {
                character.is_whitespace() || character == '/' || character == '>'
            })
            .unwrap_or(body.len());
        tags.push(Tag {
            start,
            end: cursor + 1,
            name: local(&body[..name_end]),
            closing,
            self_closing,
        });
        index = cursor + 1;
    }
    tags
}

#[derive(Clone, Debug)]
struct TextNode {
    open_start: usize,
    open_end: usize,
    close_start: usize,
    self_closing: bool,
    text: String,
}

fn decode_entities(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(offset) = rest.find('&') {
        out.push_str(&rest[..offset]);
        let remaining = &rest[offset..];
        let Some(end) = remaining.find(';') else {
            out.push_str(remaining);
            return out;
        };
        let entity = &remaining[1..end];
        let decoded = match entity {
            "amp" => Some('&'),
            "lt" => Some('<'),
            "gt" => Some('>'),
            "quot" => Some('"'),
            "apos" => Some('\''),
            other => other
                .strip_prefix("#x")
                .or_else(|| other.strip_prefix("#X"))
                .and_then(|hex| u32::from_str_radix(hex, 16).ok())
                .or_else(|| {
                    other
                        .strip_prefix('#')
                        .and_then(|decimal| decimal.parse::<u32>().ok())
                })
                .and_then(char::from_u32),
        };
        match decoded {
            Some(character) => out.push(character),
            None => out.push_str(&remaining[..=end]),
        }
        rest = &remaining[end + 1..];
    }
    out.push_str(rest);
    out
}

fn encode_text(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for character in text.chars() {
        match character {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            other => out.push(other),
        }
    }
    out
}

/// One thing a reader sees inside a paragraph: text, or an element that renders as
/// one character.
///
/// `<w:br/>` is a line break and `<w:tab/>` a tab, which is exactly how `doc.read`
/// reports them. Modelling them as pieces keeps the string a model read and the
/// string `doc.replace` matches the same string — a paragraph that contains a break
/// used to read as `"a\nb"` and match as `"ab"`, so a phrase spanning the break could
/// be read but never found.
#[derive(Clone, Debug)]
enum Piece {
    Text(TextNode),
    Break {
        start: usize,
        end: usize,
        rendered: &'static str,
    },
}

impl Piece {
    fn text(&self) -> &str {
        match self {
            Piece::Text(node) => node.text.as_str(),
            Piece::Break { rendered, .. } => rendered,
        }
    }
}

/// A `w:p` element with its text pieces and its byte range in the XML.
#[derive(Clone, Debug)]
struct ParagraphSpan {
    open_start: usize,
    open_end: usize,
    close_start: usize,
    end: usize,
    self_closing: bool,
    pieces: Vec<Piece>,
    text: String,
}

impl ParagraphSpan {
    /// Where a sibling paragraph is inserted: right after this one.
    fn insert_at(&self) -> usize {
        if self.self_closing {
            self.open_end
        } else {
            self.end
        }
    }
}

#[derive(Clone, Debug)]
struct CellSpan {
    open_end: usize,
    close_start: usize,
    end: usize,
    /// Paragraphs directly inside this cell, in document order.
    paragraphs: Vec<usize>,
}

#[derive(Clone, Debug, Default)]
struct TableSpan {
    rows: Vec<Vec<CellSpan>>,
}

/// Paragraphs and table cells with their positions, scanned once per edit.
///
/// The table shape here is deliberately the same one [`parse_document`] reports:
/// depth-1 tables, depth-1 rows and depth-1 cells, so a coordinate a model read from
/// `doc.read` addresses the same cell here. A table nested inside a cell is not
/// addressable, which is honest — it is not addressable in the reading either.
#[derive(Clone, Debug, Default)]
struct Layout {
    paragraphs: Vec<ParagraphSpan>,
    tables: Vec<TableSpan>,
}

impl Layout {
    fn cell(&self, table: usize, row: usize, column: usize) -> Option<&CellSpan> {
        self.tables.get(table)?.rows.get(row)?.get(column)
    }

    fn cell_text(&self, cell: &CellSpan) -> String {
        cell.paragraphs
            .iter()
            .filter_map(|index| self.paragraphs.get(*index))
            .map(|paragraph| paragraph.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn table_shape(&self, table: usize) -> Option<(usize, Vec<usize>)> {
        let table = self.tables.get(table)?;
        Some((
            table.rows.len(),
            table.rows.iter().map(|row| row.len()).collect(),
        ))
    }
}

fn scan_layout(xml: &str) -> Layout {
    let tags = scan_tags(xml);
    let mut layout = Layout::default();
    let mut open: Vec<usize> = Vec::new();
    let mut table_depth = 0usize;
    let mut row: Vec<CellSpan> = Vec::new();
    let mut cell: Option<CellSpan> = None;
    let mut index = 0usize;
    while index < tags.len() {
        let tag = &tags[index];
        match tag.name.as_str() {
            "tbl" if tag.closing => table_depth = table_depth.saturating_sub(1),
            "tbl" if !tag.self_closing => {
                if table_depth == 0 {
                    layout.tables.push(TableSpan::default());
                }
                table_depth += 1;
            }
            "tr" if table_depth == 1 && !tag.self_closing && !tag.closing => row.clear(),
            "tr" if table_depth == 1 && tag.closing => {
                let cells = std::mem::take(&mut row);
                if let Some(table) = layout.tables.last_mut() {
                    table.rows.push(cells);
                }
            }
            "tc" if table_depth == 1 && !tag.self_closing && !tag.closing => {
                cell = Some(CellSpan {
                    open_end: tag.end,
                    close_start: tag.end,
                    end: tag.end,
                    paragraphs: Vec::new(),
                });
            }
            "tc" if table_depth == 1 && tag.closing => {
                if let Some(mut finished) = cell.take() {
                    finished.close_start = tag.start;
                    finished.end = tag.end;
                    row.push(finished);
                }
            }
            "p" if tag.closing => {
                if let Some(id) = open.pop() {
                    let paragraph = &mut layout.paragraphs[id];
                    paragraph.close_start = tag.start;
                    paragraph.end = tag.end;
                }
            }
            "p" => {
                let id = layout.paragraphs.len();
                layout.paragraphs.push(ParagraphSpan {
                    open_start: tag.start,
                    open_end: tag.end,
                    close_start: tag.end,
                    end: tag.end,
                    self_closing: tag.self_closing,
                    pieces: Vec::new(),
                    text: String::new(),
                });
                if table_depth == 1 {
                    if let Some(cell) = cell.as_mut() {
                        cell.paragraphs.push(id);
                    }
                }
                if !tag.self_closing {
                    open.push(id);
                }
            }
            "br" | "tab" if !open.is_empty() && !tag.closing => {
                let rendered = if tag.name == "br" { "\n" } else { "\t" };
                if let Some(id) = open.last().copied() {
                    let paragraph = &mut layout.paragraphs[id];
                    paragraph.pieces.push(Piece::Break {
                        start: tag.start,
                        end: tag.end,
                        rendered,
                    });
                    paragraph.text.push_str(rendered);
                }
            }
            "t" if !open.is_empty() => {
                let target = *open.last().expect("checked");
                let node = if tag.self_closing {
                    TextNode {
                        open_start: tag.start,
                        open_end: tag.end,
                        close_start: tag.end,
                        self_closing: true,
                        text: String::new(),
                    }
                } else if let Some(close) = tags[index + 1..]
                    .iter()
                    .position(|candidate| candidate.name == "t" && candidate.closing)
                    .map(|offset| &tags[index + 1 + offset])
                {
                    let node = TextNode {
                        open_start: tag.start,
                        open_end: tag.end,
                        close_start: close.start,
                        self_closing: false,
                        text: decode_entities(&xml[tag.end..close.start]),
                    };
                    index += 1;
                    while index < tags.len() && tags[index].start < close.start {
                        index += 1;
                    }
                    node
                } else {
                    index += 1;
                    continue;
                };
                let paragraph = &mut layout.paragraphs[target];
                paragraph.text.push_str(&node.text);
                paragraph.pieces.push(Piece::Text(node));
            }
            _ => {}
        }
        index += 1;
    }
    layout
}

/// The paragraph properties (`w:pPr`) of a paragraph, as XML, when it has any.
fn paragraph_properties<'a>(xml: &'a str, paragraph: &ParagraphSpan) -> Option<&'a str> {
    let region = &xml[paragraph.open_end..paragraph.close_start.max(paragraph.open_end)];
    let trimmed = region.trim_start();
    let offset = region.len() - trimmed.len();
    if !trimmed.starts_with("<w:pPr") && !trimmed.starts_with("<pPr") {
        return None;
    }
    let close = trimmed.find("</w:pPr>")?;
    Some(&region[offset..offset + close + "</w:pPr>".len()])
}

/// Drops the two properties that would make an inserted body paragraph pretend to be
/// the paragraph it was inserted under: the heading style and the list numbering.
fn body_properties(properties: &str) -> String {
    let mut out = String::with_capacity(properties.len());
    let mut cursor = 0usize;
    while cursor < properties.len() {
        let rest = &properties[cursor..];
        let Some(offset) = rest.find('<') else {
            out.push_str(rest);
            break;
        };
        out.push_str(&rest[..offset]);
        let tag_start = cursor + offset;
        let head = &properties[tag_start..];
        let drops_style = head.starts_with("<w:pStyle");
        let drops_numbering = head.starts_with("<w:numPr>");
        let stops_numbering = head.starts_with("</w:numPr>");
        if drops_style {
            // `<w:pStyle .../>` is a self-closing element: skip up to its `>`.
            cursor = properties[tag_start..]
                .find('>')
                .map(|end| tag_start + end + 1)
                .unwrap_or(properties.len());
            continue;
        }
        if drops_numbering {
            cursor = properties[tag_start..]
                .find("</w:numPr>")
                .map(|end| tag_start + end + "</w:numPr>".len())
                .unwrap_or(properties.len());
            continue;
        }
        if stops_numbering {
            cursor = tag_start + "</w:numPr>".len();
            continue;
        }
        out.push('<');
        cursor = tag_start + 1;
    }
    out
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Selector {
    /// The behaviour every existing caller relies on: exactly one match, or refuse.
    Unique,
    /// The caller said which match it means, counted from one.
    Nth(usize),
    /// Every match.
    All,
}

#[derive(Clone, Copy, Debug)]
struct MatchHit {
    paragraph: usize,
    start: usize,
    end: usize,
}

fn find_hits(layout: &Layout, needle: &str) -> Vec<MatchHit> {
    let mut hits = Vec::new();
    if needle.is_empty() {
        return hits;
    }
    for (index, paragraph) in layout.paragraphs.iter().enumerate() {
        let mut from = 0usize;
        while from <= paragraph.text.len() {
            let Some(offset) = paragraph.text[from..].find(needle) else {
                break;
            };
            let start = from + offset;
            hits.push(MatchHit {
                paragraph: index,
                start,
                end: start + needle.len(),
            });
            from = start + needle.len();
        }
    }
    hits
}

fn select_hits(hits: Vec<MatchHit>, selector: Selector) -> Result<Vec<MatchHit>, String> {
    let total = hits.len();
    match selector {
        Selector::Unique => {
            if total != 1 {
                return Err(format!(
                    "oldText matches {total} time(s) in {DOCUMENT_PART}; doc.replace needs exactly \
                     one match. Pass `occurrence` to name which one, or `all: true` to replace \
                     every one. Nothing was written."
                ));
            }
            Ok(hits)
        }
        Selector::Nth(number) => {
            if number == 0 {
                return Err("occurrence counts from 1".to_string());
            }
            if number > total {
                return Err(format!(
                    "occurrence {number} was asked for, but oldText matches {total} time(s) in \
                     {DOCUMENT_PART}; nothing was written."
                ));
            }
            Ok(vec![hits[number - 1]])
        }
        Selector::All => {
            if hits.is_empty() {
                return Err(format!(
                    "oldText matches 0 time(s) in {DOCUMENT_PART}; nothing was written."
                ));
            }
            Ok(hits)
        }
    }
}

#[derive(Clone, Debug)]
struct TextEdit {
    start: usize,
    end: usize,
    text: String,
}

fn apply_edits(xml: &str, edits: &[TextEdit]) -> String {
    let mut ordered: Vec<&TextEdit> = edits.iter().collect();
    ordered.sort_by_key(|edit| (edit.start, edit.end));
    let mut out = xml.to_string();
    for edit in ordered.into_iter().rev() {
        out.replace_range(edit.start..edit.end, &edit.text);
    }
    out
}

fn needs_preserve(text: &str) -> bool {
    text.chars()
        .next()
        .map(char::is_whitespace)
        .unwrap_or(false)
        || text
            .chars()
            .last()
            .map(char::is_whitespace)
            .unwrap_or(false)
}

fn open_tag(original: &str, preserve: bool, self_closing: bool) -> String {
    let body = if self_closing {
        original.trim_end_matches('>').trim_end_matches('/')
    } else {
        original.trim_end_matches('>')
    };
    let mut tag = body.to_string();
    if preserve && !tag.contains("xml:space") {
        tag.push_str(" xml:space=\"preserve\"");
    }
    tag.push('>');
    tag
}

/// Serialises text that may contain `\n` for one `w:t` region.
///
/// A newline becomes `<w:br/>` inside the same run: a text replacement must not change
/// how many paragraphs the document has (that is the structural promise `doc.replace`
/// makes and its callers rely on), and a line break is what the caller asked for. A
/// caller who wants *new paragraphs* uses the `insertParagraphs` operation, which
/// inserts real `w:p` elements.
fn render_text_content(plain: &str) -> (String, bool) {
    if !plain.contains('\n') {
        return (encode_text(plain), false);
    }
    let mut out = String::new();
    for (index, segment) in plain.split('\n').enumerate() {
        if index > 0 {
            out.push_str("</w:t><w:br/><w:t xml:space=\"preserve\">");
        }
        out.push_str(&encode_text(segment));
    }
    (out, true)
}

fn piece_edits(
    xml: &str,
    paragraph: &ParagraphSpan,
    hits: &[MatchHit],
    new_text: &str,
) -> Vec<TextEdit> {
    let mut edits = Vec::new();
    let mut offset = 0usize;
    let mut placed = false;
    for piece in &paragraph.pieces {
        let piece_start = offset;
        let length = piece.text().len();
        let piece_end = piece_start + length;
        offset = piece_end;
        let overlapping: Vec<&MatchHit> = hits
            .iter()
            .filter(|hit| hit.start < piece_end && hit.end > piece_start)
            .collect();
        if overlapping.is_empty() {
            continue;
        }
        match piece {
            Piece::Text(node) => {
                let mut plain = String::new();
                let mut cursor = 0usize;
                for hit in overlapping {
                    let local_start = hit.start.saturating_sub(piece_start).min(length);
                    let local_end = hit.end.saturating_sub(piece_start).min(length);
                    if local_start > cursor {
                        plain.push_str(&node.text[cursor..local_start]);
                    }
                    if !placed && hit.start >= piece_start && hit.start < piece_end {
                        plain.push_str(new_text);
                        placed = true;
                    }
                    cursor = cursor.max(local_end);
                }
                if cursor < length {
                    plain.push_str(&node.text[cursor..]);
                }
                let (content, contains_break) = render_text_content(&plain);
                let needs = needs_preserve(&plain);
                let original = &xml[node.open_start..node.open_end];
                let edit = if node.self_closing {
                    TextEdit {
                        start: node.open_start,
                        end: node.open_end,
                        text: format!(
                            "{}{content}</w:t>",
                            open_tag(original, needs || contains_break, true)
                        ),
                    }
                } else if contains_break {
                    TextEdit {
                        start: node.open_start,
                        end: node.close_start,
                        text: format!("<w:t xml:space=\"preserve\">{content}"),
                    }
                } else if needs && !original.contains("xml:space") {
                    TextEdit {
                        start: node.open_start,
                        end: node.close_start,
                        text: format!("{}{content}", open_tag(original, true, false)),
                    }
                } else {
                    TextEdit {
                        start: node.open_end,
                        end: node.close_start,
                        text: content,
                    }
                };
                edits.push(edit);
            }
            Piece::Break { start, end, .. } => {
                let carries_text = !placed
                    && overlapping
                        .iter()
                        .any(|hit| hit.start >= piece_start && hit.start < piece_end);
                let (content, _) = render_text_content(new_text);
                if carries_text {
                    placed = true;
                    edits.push(TextEdit {
                        start: *start,
                        end: *end,
                        text: format!("<w:t xml:space=\"preserve\">{content}</w:t>"),
                    });
                } else {
                    edits.push(TextEdit {
                        start: *start,
                        end: *end,
                        text: String::new(),
                    });
                }
            }
        }
    }
    edits
}

/// Which paragraph the reader should touch for a replacement, and how many runs the
/// match had to cross — the numbers `doc.replace` reports.
struct ReplacementPlan {
    edits: Vec<TextEdit>,
    paragraphs: Vec<usize>,
    spans_touched: usize,
    occurrences: usize,
    /// How many times `oldText` matched before this edit, whether or not the caller
    /// replaced all of them. What `matchSummary` reports as "of M".
    matched_total: usize,
}

fn plan_replacement(
    xml: &str,
    layout: &Layout,
    old: &str,
    new_text: &str,
    selector: Selector,
) -> Result<ReplacementPlan, String> {
    let hits = find_hits(layout, old);
    let matched_total = hits.len();
    let hits = select_hits(hits, selector)?;
    let mut edits = Vec::new();
    let mut paragraphs = Vec::new();
    let mut spans_touched = 0usize;
    let mut index = 0usize;
    while index < hits.len() {
        let paragraph_index = hits[index].paragraph;
        let mut group: Vec<MatchHit> = Vec::new();
        while index < hits.len() && hits[index].paragraph == paragraph_index {
            group.push(hits[index]);
            index += 1;
        }
        let paragraph = &layout.paragraphs[paragraph_index];
        spans_touched += group.len();
        paragraphs.push(paragraph_index);
        edits.extend(piece_edits(xml, paragraph, &group, new_text));
    }
    Ok(ReplacementPlan {
        edits,
        paragraphs,
        spans_touched,
        occurrences: hits.len(),
        matched_total,
    })
}

/// Writes `text` into a table cell addressed by coordinates or by the label next to it.
enum CellTarget {
    Coordinates {
        table: usize,
        row: usize,
        column: usize,
    },
    Label {
        label: String,
        offset: usize,
    },
}

struct FillPlan {
    edits: Vec<TextEdit>,
    table: usize,
    row: usize,
    column: usize,
}

fn cell_runs(text: &str) -> String {
    let mut out = String::new();
    for (index, segment) in text.split('\n').enumerate() {
        if index > 0 {
            out.push_str("</w:t><w:br/><w:t xml:space=\"preserve\">");
        }
        out.push_str(&encode_text(segment));
    }
    format!("<w:r><w:t xml:space=\"preserve\">{out}</w:t></w:r>")
}

fn resolve_cell_target(
    layout: &Layout,
    target: &CellTarget,
) -> Result<(usize, usize, usize), String> {
    match target {
        CellTarget::Coordinates { table, row, column } => {
            let Some(shape) = layout.table_shape(*table) else {
                return Err(format!(
                    "table {table} does not exist; the document has {} table(s), numbered from 0",
                    layout.tables.len()
                ));
            };
            if *row >= shape.0 {
                return Err(format!(
                    "table {table} has {} row(s), numbered from 0; row {row} is out of range",
                    shape.0
                ));
            }
            if *column >= shape.1[*row] {
                return Err(format!(
                    "table {table} row {row} has {} cell(s), numbered from 0; column {column} is \
                     out of range",
                    shape.1[*row]
                ));
            }
            Ok((*table, *row, *column))
        }
        CellTarget::Label { label, offset } => {
            let mut found: Vec<(usize, usize, usize)> = Vec::new();
            for (table_index, table) in layout.tables.iter().enumerate() {
                for (row_index, row) in table.rows.iter().enumerate() {
                    for (column_index, cell) in row.iter().enumerate() {
                        if layout.cell_text(cell).trim() == label.trim() {
                            found.push((table_index, row_index, column_index));
                        }
                    }
                }
            }
            match found.len() {
                0 => Err(format!(
                    "no table cell contains the label {label:?}; doc.read shows each cell's text, \
                     take the label from there"
                )),
                1 => {
                    let (table, row, column) = found[0];
                    let target_column = column as i64 + *offset as i64;
                    if target_column < 0 {
                        return Err(format!(
                            "labelOffset {offset} points left of the table; nothing was written"
                        ));
                    }
                    let width = layout
                        .table_shape(table)
                        .map(|shape| shape.1[row])
                        .unwrap_or_default();
                    if target_column as usize >= width {
                        return Err(format!(
                            "the label {label:?} is in table {table} row {row} column {column}, and \
                             labelOffset {offset} would reach column {target_column}, but the row \
                             has {width} cell(s)"
                        ));
                    }
                    Ok((table, row, target_column as usize))
                }
                other => Err(format!(
                    "the label {label:?} appears in {other} table cells; it must be unique. Use \
                     `table`, `row` and `column` instead. Nothing was written."
                )),
            }
        }
    }
}

fn plan_fill_cell(
    xml: &str,
    layout: &Layout,
    target: &CellTarget,
    text: &str,
) -> Result<FillPlan, String> {
    let (table, row, column) = resolve_cell_target(layout, target)?;
    let cell = layout
        .cell(table, row, column)
        .ok_or_else(|| format!("table {table} row {row} column {column} is not a cell"))?;
    let existing = layout.cell_text(cell);
    let label_cell = matches!(target, CellTarget::Label { offset: 0, .. });
    if !existing.trim().is_empty() && !label_cell {
        return Err(format!(
            "table {table} row {row} column {column} already contains {:?}; doc.replace fills an \
             empty cell. Use the text replacement for a cell that already holds text.",
            existing.trim()
        ));
    }
    let paragraph = cell
        .paragraphs
        .first()
        .and_then(|index| layout.paragraphs.get(*index));
    let runs = cell_runs(text);
    let edits = match paragraph {
        Some(paragraph) if label_cell => vec![TextEdit {
            start: paragraph.close_start,
            end: paragraph.close_start,
            text: runs,
        }],
        Some(paragraph) => {
            let properties = paragraph_properties(xml, paragraph).unwrap_or_default();
            if paragraph.self_closing {
                vec![TextEdit {
                    start: paragraph.open_start,
                    end: paragraph.open_end,
                    text: format!("<w:p>{properties}{runs}</w:p>"),
                }]
            } else {
                vec![TextEdit {
                    start: paragraph.open_end,
                    end: paragraph.close_start,
                    text: format!("{properties}{runs}"),
                }]
            }
        }
        None => vec![TextEdit {
            start: cell.open_end,
            end: cell.open_end,
            text: format!("<w:p>{runs}</w:p>"),
        }],
    };
    Ok(FillPlan {
        edits,
        table,
        row,
        column,
    })
}

struct InsertPlan {
    edits: Vec<TextEdit>,
    anchor: usize,
    inserted: usize,
}

fn insert_runs(text: &str) -> String {
    format!(
        "<w:r><w:t xml:space=\"preserve\">{}</w:t></w:r>",
        encode_text(text)
    )
}

fn plan_insert_paragraphs(
    xml: &str,
    layout: &Layout,
    anchor_text: &str,
    text: &str,
    inherit_style: bool,
) -> Result<InsertPlan, String> {
    let mut candidates: Vec<usize> = Vec::new();
    for (index, paragraph) in layout.paragraphs.iter().enumerate() {
        if !paragraph.text.trim().is_empty() && paragraph.text.trim() == anchor_text.trim() {
            candidates.push(index);
        }
    }
    let anchor = match candidates.len() {
        0 => {
            return Err(format!(
                "no paragraph is exactly {anchor_text:?}; doc.read reports one paragraph per line, \
                 so take the anchor from there. Nothing was written."
            ))
        }
        1 => candidates[0],
        other => {
            return Err(format!(
                "{other} paragraphs are exactly {anchor_text:?}; an insert needs a unique anchor. \
                 Nothing was written."
            ))
        }
    };
    let paragraph = &layout.paragraphs[anchor];
    let properties = paragraph_properties(xml, paragraph).unwrap_or("");
    let properties = if inherit_style {
        properties.to_string()
    } else {
        body_properties(properties)
    };
    let mut lines: Vec<&str> = text.split('\n').collect();
    if lines
        .last()
        .map(|line| line.trim().is_empty())
        .unwrap_or(false)
    {
        lines.pop();
    }
    if lines.is_empty() {
        return Err("newText holds no paragraph to insert".to_string());
    }
    let mut inserted = String::new();
    for line in &lines {
        if line.trim().is_empty() {
            inserted.push_str(&format!("<w:p>{properties}</w:p>"));
        } else {
            inserted.push_str(&format!("<w:p>{properties}{}</w:p>", insert_runs(line)));
        }
    }
    let at = paragraph.insert_at();
    Ok(InsertPlan {
        edits: vec![TextEdit {
            start: at,
            end: at,
            text: inserted,
        }],
        anchor,
        inserted: lines.len(),
    })
}

// ---------------------------------------------------------------------------
// insertImage
// ---------------------------------------------------------------------------

/// Where a picture's `r:embed` is resolved: the main document's relationships part.
const RELATIONSHIPS_PART: &str = "word/_rels/document.xml.rels";
/// What each extension in the package means. A media part with no declaration is a
/// package Word offers to repair.
const CONTENT_TYPES_PART: &str = "[Content_Types].xml";
/// Where media parts live, relative to the package root.
const MEDIA_PREFIX: &str = "word/media/";
const IMAGE_RELATIONSHIP_TYPE: &str =
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image";
/// DrawingML measures in English Metric Units: 914 400 to the inch, so 9 525 to a pixel
/// at the 96 dpi an image written for a screen reports.
const EMU_PER_PIXEL: u64 = 9_525;
/// The largest edge a picture may be *placed* at, in pixels at 96 dpi.
///
/// The unit is the drawing's extent — the size the paragraph reserves for the picture, which is
/// what `width`/`height` name — and not the size of the image file: the bytes go into the package
/// unchanged whatever this says, and Word scales them to the extent. So this is a page-geometry
/// sanity bound, and the honest page-geometry numbers here are the text column: 2 000 px is a
/// little over three columns wide, so no figure a page can show comes near it and `width: 100000`
/// is a typo. A typo must not become a file.
///
/// [`pet_kernel::media::MAX_IMAGE_EDGE`] bounds a different edge and is a different number: the
/// pixels of the *source* picture before it travels to a vision endpoint, which downsamples an
/// 8000-px screenshot whether or not anyone asked. A picture too wide for that budget is still a
/// picture a document can place, and a picture a document places at 2 000 px is one no endpoint
/// ever sees.
const DOC_PAGE_IMAGE_MAX_EDGE_PX: u64 = 2_000;
/// The box a picture with no explicit size is fitted into, in pixels at 96 dpi: the text
/// column of a page with one-inch margins (6.27 in), and the height a figure may take on
/// one page (8.3 in). A picture wider *or* taller than the box is scaled down to fit it,
/// never up.
const TEXT_COLUMN_PX: u64 = 600;
const TEXT_COLUMN_HEIGHT_PX: u64 = 800;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ImageKind {
    Png,
    Jpeg,
}

impl ImageKind {
    fn extension(self) -> &'static str {
        match self {
            ImageKind::Png => "png",
            ImageKind::Jpeg => "jpeg",
        }
    }

    fn content_type(self) -> &'static str {
        match self {
            ImageKind::Png => "image/png",
            ImageKind::Jpeg => "image/jpeg",
        }
    }
}

const PNG_SIGNATURE: &[u8] = b"\x89PNG\r\n\x1a\n";
const PNG_IEND: &[u8] = b"\x00\x00\x00\x00IEND\xaeB`\x82";

/// What the bytes are, and how big the picture in them says it is.
///
/// The format is decided from the bytes and never from the file name: a `.png` that
/// holds a JPEG is a JPEG, and a `.png` that holds a sentence is refused. A file that
/// starts like an image and does not end like one is refused as truncated — half a
/// picture in a report is not a picture, and nothing downstream would notice.
fn sniff_image(bytes: &[u8]) -> Result<(ImageKind, u64, u64), String> {
    if bytes.len() < 16 {
        return Err(format!(
            "the file is {} byte(s) and cannot hold an image",
            bytes.len()
        ));
    }
    if bytes.starts_with(PNG_SIGNATURE) {
        if bytes.len() < 33 || &bytes[12..16] != b"IHDR" {
            return Err("the bytes start like a PNG but the IHDR header is missing".to_string());
        }
        if !bytes.ends_with(PNG_IEND) {
            return Err(
                "the PNG is truncated: the bytes start like a PNG but do not end with IEND"
                    .to_string(),
            );
        }
        let width = u32::from_be_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]) as u64;
        let height = u32::from_be_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]) as u64;
        if width == 0 || height == 0 {
            return Err("the PNG's IHDR names a 0-pixel edge".to_string());
        }
        return Ok((ImageKind::Png, width, height));
    }
    if bytes.starts_with(&[0xFF, 0xD8]) {
        if !bytes.ends_with(&[0xFF, 0xD9]) {
            return Err(
                "the JPEG is truncated: the bytes start like a JPEG but do not end with EOI"
                    .to_string(),
            );
        }
        let (width, height) = jpeg_size(bytes)?;
        return Ok((ImageKind::Jpeg, width, height));
    }
    Err(format!(
        "the bytes are neither PNG (`89 50 4E 47`) nor JPEG (`FF D8 FF`); they start with \
         {:02X?}",
        &bytes[..4]
    ))
}

/// The frame size out of a JPEG's `SOFn` segment: the only place a JPEG states how big
/// it is.
fn jpeg_size(bytes: &[u8]) -> Result<(u64, u64), String> {
    let mut cursor = 2usize;
    while cursor + 4 <= bytes.len() {
        if bytes[cursor] != 0xFF {
            return Err("the JPEG has a segment that does not start with 0xFF".to_string());
        }
        let mut marker_at = cursor + 1;
        while marker_at < bytes.len() && bytes[marker_at] == 0xFF {
            marker_at += 1;
        }
        if marker_at >= bytes.len() {
            break;
        }
        let marker = bytes[marker_at];
        // Standalone markers carry no length field.
        if marker == 0xD8 || marker == 0x01 || (0xD0..=0xD7).contains(&marker) {
            cursor = marker_at + 1;
            continue;
        }
        // Start of scan or end of image: no frame header is coming.
        if marker == 0xD9 || marker == 0xDA {
            break;
        }
        if marker_at + 2 >= bytes.len() {
            break;
        }
        let length = u16::from_be_bytes([bytes[marker_at + 1], bytes[marker_at + 2]]) as usize;
        // `C4`, `C8` and `CC` share the SOF range but are Huffman, extension and
        // arithmetic-coding tables, not frames.
        let is_frame = (0xC0..=0xCF).contains(&marker) && !matches!(marker, 0xC4 | 0xC8 | 0xCC);
        if is_frame {
            // Length, then precision (1 byte), height (2), width (2): the payload starts
            // one byte after the length field.
            if marker_at + 8 > bytes.len() {
                break;
            }
            let height = u16::from_be_bytes([bytes[marker_at + 4], bytes[marker_at + 5]]) as u64;
            let width = u16::from_be_bytes([bytes[marker_at + 6], bytes[marker_at + 7]]) as u64;
            if width == 0 || height == 0 {
                return Err("the JPEG's frame header names a 0-pixel edge".to_string());
            }
            return Ok((width, height));
        }
        if length < 2 {
            return Err("the JPEG has a segment with an impossible length".to_string());
        }
        cursor = marker_at + 1 + length;
    }
    Err("the JPEG has no frame header, so its size cannot be read".to_string())
}

/// One image file, read and sniffed: what it is, how big it is, and the bytes that go
/// into the package unchanged.
struct ImageFile {
    bytes: Vec<u8>,
    kind: ImageKind,
    width: u64,
    height: u64,
    sha256: String,
}

fn load_image(path: &str) -> Result<ImageFile, String> {
    let bytes = read_input(path).map_err(|error| error.message().to_string())?;
    let (kind, width, height) =
        sniff_image(&bytes).map_err(|message| format!("{path}: {message}"))?;
    let sha256 = sha256_digest(&bytes);
    Ok(ImageFile {
        bytes,
        kind,
        width,
        height,
        sha256,
    })
}

/// The pixel size the picture is written at: the caller's, or the header's, fitted into
/// the text column when the header's is wider than one.
fn image_size(
    natural: (u64, u64),
    requested: (Option<usize>, Option<usize>),
) -> Result<(u64, u64), String> {
    let (natural_width, natural_height) = natural;
    let checked = |value: Option<usize>, name: &str| -> Result<Option<u64>, String> {
        let Some(value) = value else { return Ok(None) };
        let px = value as u64;
        if px == 0 || px > DOC_PAGE_IMAGE_MAX_EDGE_PX {
            return Err(format!(
                "{name} must be between 1 and {DOC_PAGE_IMAGE_MAX_EDGE_PX} pixels; {px} is not a \
                 size a page can hold. Nothing was written."
            ));
        }
        Ok(Some(px))
    };
    let width = checked(requested.0, "width")?;
    let height = checked(requested.1, "height")?;
    // One edge from the image's own aspect ratio: rounded, and never zero.
    let scaled = |px: u64, numerator: u64, denominator: u64| -> u64 {
        ((px.saturating_mul(numerator) + denominator / 2) / denominator).max(1)
    };
    let size = match (width, height) {
        (Some(width), Some(height)) => (width, height),
        (Some(width), None) => (width, scaled(width, natural_height, natural_width)),
        (None, Some(height)) => (scaled(height, natural_width, natural_height), height),
        (None, None) => {
            let fits = natural_width <= TEXT_COLUMN_PX && natural_height <= TEXT_COLUMN_HEIGHT_PX;
            // The tighter of the two constraints decides which edge is the box's: fitting a
            // wide image by its width and a tall one by its height keeps both inside the
            // page and keeps the shape.
            if fits {
                (natural_width, natural_height)
            } else if TEXT_COLUMN_PX.saturating_mul(natural_height)
                <= TEXT_COLUMN_HEIGHT_PX.saturating_mul(natural_width)
            {
                (
                    TEXT_COLUMN_PX,
                    scaled(TEXT_COLUMN_PX, natural_height, natural_width),
                )
            } else {
                (
                    scaled(TEXT_COLUMN_HEIGHT_PX, natural_width, natural_height),
                    TEXT_COLUMN_HEIGHT_PX,
                )
            }
        }
    };
    Ok(size)
}

/// `width`, `height` and `alt` as the caller gave them.
struct ImageArguments {
    size: (Option<usize>, Option<usize>),
    alt: String,
}

fn image_arguments(arguments: &Value) -> Result<ImageArguments, ToolError> {
    let alt = match arguments.get("alt") {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(text)) => {
            if text.chars().any(char::is_control) {
                return Err(ToolError::invalid_input(
                    "alt must not hold control characters: it is written into an XML attribute",
                ));
            }
            text.clone()
        }
        Some(_) => return Err(ToolError::invalid_input("alt must be a string")),
    };
    Ok(ImageArguments {
        size: (
            unsigned_argument(arguments, "width")?,
            unsigned_argument(arguments, "height")?,
        ),
        alt,
    })
}

/// Text for an XML attribute value: the five characters an attribute cannot hold raw.
fn encode_attribute(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for character in text.chars() {
        match character {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&apos;"),
            other => out.push(other),
        }
    }
    out
}

/// The value of every `name="..."` attribute in a fragment, whichever quote it uses and
/// whichever namespace prefix the name carries.
///
/// The parts involved are flat attribute lists, and a missed id is the worst outcome
/// here — the id written next would duplicate one already in the file — so this reads
/// both quote styles and accepts `r:id` as `id`.
fn attribute_values<'a>(xml: &'a str, name: &str) -> Vec<&'a str> {
    fn name_char(byte: u8) -> bool {
        byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-' | b'.')
    }
    let bytes = xml.as_bytes();
    let mut values = Vec::new();
    let mut index = 0usize;
    while let Some(offset) = xml[index..].find(name) {
        let at = index + offset;
        index = at + name.len();
        // A whole name: `Id` is not the tail of `rId`, but `r:embed` is `embed`.
        let before_ok = at == 0 || !name_char(bytes[at - 1]);
        let after = at + name.len();
        let after_ok = after >= bytes.len() || !name_char(bytes[after]);
        if !(before_ok && after_ok) {
            continue;
        }
        let mut cursor = after;
        while cursor < bytes.len() && bytes[cursor].is_ascii_whitespace() {
            cursor += 1;
        }
        if cursor >= bytes.len() || bytes[cursor] != b'=' {
            continue;
        }
        cursor += 1;
        while cursor < bytes.len() && bytes[cursor].is_ascii_whitespace() {
            cursor += 1;
        }
        if cursor >= bytes.len() {
            break;
        }
        let quote = bytes[cursor];
        if quote != b'"' && quote != b'\'' {
            continue;
        }
        let start = cursor + 1;
        let Some(end) = xml[start..].find(quote as char) else {
            break;
        };
        values.push(&xml[start..start + end]);
        index = start + end;
    }
    values
}

/// The next `rId{n}` the relationships part does not use.
fn next_relationship_id(rels: &str) -> String {
    let taken = attribute_values(rels, "Id");
    let mut highest = 0u64;
    for value in &taken {
        if let Some(number) = value
            .strip_prefix("rId")
            .and_then(|rest| rest.parse::<u64>().ok())
        {
            highest = highest.max(number);
        }
    }
    let mut next = highest + 1;
    loop {
        let candidate = format!("rId{next}");
        if !taken.iter().any(|value| *value == candidate) {
            return candidate;
        }
        next += 1;
    }
}

/// The next free `word/media/image{n}.{ext}`.
///
/// Word numbers its own media parts this way, so a picture added to a document that
/// already has some continues the series instead of overwriting one a paragraph points
/// at.
fn next_media_part(existing: &[String], kind: ImageKind) -> String {
    let mut highest = 0u64;
    for name in existing {
        let Some(rest) = name.strip_prefix(MEDIA_PREFIX) else {
            continue;
        };
        let stem = rest.split('.').next().unwrap_or_default();
        if let Some(number) = stem
            .strip_prefix("image")
            .and_then(|digits| digits.parse::<u64>().ok())
        {
            highest = highest.max(number);
        }
    }
    let mut next = highest + 1;
    loop {
        let candidate = format!("{MEDIA_PREFIX}image{next}.{}", kind.extension());
        if !existing.contains(&candidate) {
            return candidate;
        }
        next += 1;
    }
}

/// The next id no `wp:docPr` in the document uses. Drawing ids are document-wide, and a
/// duplicate makes Word renumber or drop a picture.
fn next_drawing_id(xml: &str) -> u64 {
    let mut highest = 0u64;
    for tag in scan_tags(xml) {
        if tag.closing || tag.name != "docPr" {
            continue;
        }
        if let Some(value) = attribute_values(&xml[tag.start..tag.end], "id").first() {
            if let Ok(number) = value.parse::<u64>() {
                highest = highest.max(number);
            }
        }
    }
    highest + 1
}

fn read_text_part(package: &[u8], part: &str) -> Result<String, String> {
    let bytes = read_part(package, part)?;
    String::from_utf8(bytes).map_err(|error| format!("{part} is not valid UTF-8: {error}"))
}

/// A text part this operation cannot do without: read, or refused by name with the reason
/// the caller needs.
fn required_text_part(package: &[u8], part: &str, why: &str) -> Result<String, String> {
    read_text_part(package, part).map_err(|error| format!("{error}; {why}"))
}

/// The content types part with a default for this image format, or `None` when the part
/// already declares it.
///
/// `None` matters as much as `Some`: every part this operation does not name has to come
/// through byte for byte, so a content types part that needs no change must not be
/// rewritten, and a declaration that already exists is never added twice.
fn content_types_with(xml: &str, kind: ImageKind) -> Result<Option<String>, String> {
    let extension = kind.extension();
    for tag in scan_tags(xml) {
        if tag.closing || tag.name != "Default" {
            continue;
        }
        let element = &xml[tag.start..tag.end];
        if !attribute_values(element, "Extension")
            .iter()
            .any(|value| value.eq_ignore_ascii_case(extension))
        {
            continue;
        }
        let declared = attribute_values(element, "ContentType")
            .first()
            .copied()
            .unwrap_or_default();
        if !declared.eq_ignore_ascii_case(kind.content_type()) {
            return Err(format!(
                "{CONTENT_TYPES_PART} declares {extension:?} as {declared:?}, not {:?}; an image \
                 written under that declaration would not be the image this format says it is. \
                 Nothing was written.",
                kind.content_type()
            ));
        }
        return Ok(None);
    }
    let close = xml.find("</Types>").ok_or_else(|| {
        format!(
            "{CONTENT_TYPES_PART} has no `</Types>` element to add a default to; nothing was \
             written"
        )
    })?;
    let mut out = String::with_capacity(xml.len() + 64);
    out.push_str(&xml[..close]);
    out.push_str(&format!(
        "<Default Extension=\"{extension}\" ContentType=\"{}\"/>",
        kind.content_type()
    ));
    out.push_str(&xml[close..]);
    Ok(Some(out))
}

/// The relationships part with one more relationship: the picture's `r:embed` resolves
/// through it.
fn relationships_with(xml: &str, relationship_id: &str, target: &str) -> Result<String, String> {
    let close = xml.find("</Relationships>").ok_or_else(|| {
        format!(
            "{RELATIONSHIPS_PART} has no `</Relationships>` element to add a relationship to; \
             nothing was written"
        )
    })?;
    let mut out = String::with_capacity(xml.len() + 160);
    out.push_str(&xml[..close]);
    out.push_str(&format!(
        "<Relationship Id=\"{relationship_id}\" Type=\"{IMAGE_RELATIONSHIP_TYPE}\" \
         Target=\"{target}\"/>"
    ));
    out.push_str(&xml[close..]);
    Ok(out)
}

/// The paragraph that holds one inline picture.
///
/// `xmlns:a`, `xmlns:pic` and `xmlns:r` are declared on the elements that use them rather
/// than assumed on the document root: this markup is inserted into whatever root the
/// document has, and an undeclared prefix is invalid XML, not merely a picture Word
/// ignores.
fn drawing_paragraph(
    properties: &str,
    relationship_id: &str,
    drawing_id: u64,
    picture_name: &str,
    alt: &str,
    (cx, cy): (u64, u64),
) -> String {
    let description = if alt.is_empty() {
        String::new()
    } else {
        format!(" descr=\"{}\"", encode_attribute(alt))
    };
    format!(
        "<w:p>{properties}<w:r><w:drawing>\
         <wp:inline xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\" \
         xmlns:pic=\"http://schemas.openxmlformats.org/drawingml/2006/picture\">\
         <wp:extent cx=\"{cx}\" cy=\"{cy}\"/>\
         <wp:docPr id=\"{drawing_id}\" name=\"Picture {drawing_id}\"{description}/>\
         <wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect=\"1\"/>\
         </wp:cNvGraphicFramePr>\
         <a:graphic><a:graphicData uri=\"http://schemas.openxmlformats.org/drawingml/2006/picture\">\
         <pic:pic><pic:nvPicPr><pic:cNvPr id=\"0\" name=\"{picture_name}\"/><pic:cNvPicPr/>\
         </pic:nvPicPr><pic:blipFill>\
         <a:blip xmlns:r=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships\" \
         r:embed=\"{relationship_id}\"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>\
         <pic:spPr><a:xfrm><a:off x=\"0\" y=\"0\"/><a:ext cx=\"{cx}\" cy=\"{cy}\"/></a:xfrm>\
         <a:prstGeom prst=\"rect\"/></pic:spPr></pic:pic></a:graphicData></a:graphic>\
         </wp:inline></w:drawing></w:r></w:p>"
    )
}

/// The one body paragraph whose text is exactly `anchor_text`.
///
/// "Body" is the part the structural check can account for: a paragraph inside a table
/// cell is not counted in the document's paragraph total, so inserting a picture after
/// one would change a cell while the report said the document's shape was unchanged.
fn body_anchor(layout: &Layout, anchor_text: &str) -> Result<usize, String> {
    let mut candidates: Vec<usize> = Vec::new();
    for (index, paragraph) in layout.paragraphs.iter().enumerate() {
        if !paragraph.text.trim().is_empty() && paragraph.text.trim() == anchor_text.trim() {
            candidates.push(index);
        }
    }
    let anchor = match candidates.len() {
        0 => {
            return Err(format!(
                "no paragraph is exactly {anchor_text:?}; doc.read reports one paragraph per line, \
                 so take the anchor from there. Nothing was written."
            ))
        }
        1 => candidates[0],
        other => {
            return Err(format!(
                "{other} paragraphs are exactly {anchor_text:?}; an insert needs a unique anchor. \
                 Nothing was written."
            ))
        }
    };
    let in_cell = layout.tables.iter().any(|table| {
        table
            .rows
            .iter()
            .any(|row| row.iter().any(|cell| cell.paragraphs.contains(&anchor)))
    });
    if in_cell {
        return Err(format!(
            "{anchor_text:?} is inside a table cell; an image is inserted between body \
             paragraphs, and a cell's paragraph is not one. Nothing was written."
        ));
    }
    Ok(anchor)
}

fn plan_insert_image(
    xml: &str,
    package: &[u8],
    layout: &Layout,
    anchor_text: &str,
    image: &ImageFile,
    arguments: &Value,
) -> Result<Plan, String> {
    let image_arguments = image_arguments(arguments).map_err(|error| error.message)?;
    let (width_px, height_px) = image_size((image.width, image.height), image_arguments.size)?;
    let anchor = body_anchor(layout, anchor_text)?;
    let paragraph = &layout.paragraphs[anchor];
    let properties = body_properties(paragraph_properties(xml, paragraph).unwrap_or(""));
    let drawing_id = next_drawing_id(xml);
    let entries: Vec<String> = entry_stamps(package)?.into_keys().collect();
    let media_part = next_media_part(&entries, image.kind);
    let picture_name = media_part.trim_start_matches(MEDIA_PREFIX).to_string();
    let rels = required_text_part(
        package,
        RELATIONSHIPS_PART,
        "so a picture has nowhere to be attached; nothing was written",
    )?;
    let relationship_id = next_relationship_id(&rels);
    let mut replaced = vec![(
        RELATIONSHIPS_PART.to_string(),
        relationships_with(&rels, &relationship_id, &format!("media/{picture_name}"))?.into_bytes(),
    )];
    let content_types = required_text_part(
        package,
        CONTENT_TYPES_PART,
        "so the media part could not be declared; nothing was written",
    )?;
    if let Some(content_types) = content_types_with(&content_types, image.kind)? {
        replaced.push((CONTENT_TYPES_PART.to_string(), content_types.into_bytes()));
    }
    let emu = (
        width_px.saturating_mul(EMU_PER_PIXEL),
        height_px.saturating_mul(EMU_PER_PIXEL),
    );
    let inserted = drawing_paragraph(
        &properties,
        &relationship_id,
        drawing_id,
        &picture_name,
        &image_arguments.alt,
        emu,
    );
    let at = paragraph.insert_at();
    let sha256 = image.sha256.clone();
    let bytes = image.bytes.len();
    Ok(Plan {
        edits: vec![TextEdit {
            start: at,
            end: at,
            text: inserted,
        }],
        paragraph_delta: 1,
        probe: String::new(),
        xml_probe: format!("r:embed=\"{relationship_id}\""),
        paragraph_index: anchor,
        runs_touched: 1,
        summary: format!(
            "inserted a {width_px}x{height_px} {}, {bytes} byte image as {media_part} \
             ({relationship_id}) after paragraph {anchor}; the media part is the file that was \
             read, byte for byte",
            image.kind.extension()
        ),
        match_summary: None,
        details: json!({
            "image": {
                "mediaPart": media_part,
                "relationshipId": relationship_id,
                "drawingId": drawing_id,
                "contentType": image.kind.content_type(),
                "widthPx": width_px,
                "heightPx": height_px,
                "widthEmu": emu.0,
                "heightEmu": emu.1,
                "alt": image_arguments.alt,
                "bytes": bytes,
                "sha256": sha256,
            }
        }),
        package: PackagePatch {
            replaced,
            added: vec![(media_part, image.bytes.clone())],
        },
    })
}

// ---------------------------------------------------------------------------
// the pictures a package embeds, for the artifacts checker
// ---------------------------------------------------------------------------

/// What a package's body embeds as pictures, and where each of them lives.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DocxImages {
    /// How many picture references the body makes.
    pub references: usize,
    /// The media parts those references resolve to, in document order.
    pub media_parts: Vec<String>,
}

/// A relationship target as a package-absolute part name.
///
/// A relationship's `Target` is relative to the folder of the part that owns the
/// relationships, so `media/image1.png` in `word/_rels/document.xml.rels` is
/// `word/media/image1.png`, and a `../` climbs out of `word/`.
fn resolve_relationship_target(target: &str) -> Option<String> {
    if target.starts_with('/') {
        return Some(target.trim_start_matches('/').to_string());
    }
    if target.contains("://") {
        // An absolute URI is a link, not a part of this package.
        return None;
    }
    let mut segments: Vec<&str> = vec!["word"];
    for segment in target.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                segments.pop();
            }
            other => segments.push(other),
        }
    }
    Some(segments.join("/"))
}

/// The document part's relationships: `id -> Some(part)` for a target inside the package,
/// `id -> None` for one that points outside it.
fn document_relationships(package: &[u8]) -> Result<BTreeMap<String, Option<String>>, String> {
    let mut relationships: BTreeMap<String, Option<String>> = BTreeMap::new();
    let Ok(xml) = read_text_part(package, RELATIONSHIPS_PART) else {
        return Ok(relationships);
    };
    for tag in scan_tags(&xml) {
        if tag.closing || tag.name != "Relationship" {
            continue;
        }
        let element = &xml[tag.start..tag.end];
        let ids = attribute_values(element, "Id");
        let Some(id) = ids.first() else {
            continue;
        };
        let external = attribute_values(element, "TargetMode")
            .iter()
            .any(|mode| mode.eq_ignore_ascii_case("External"));
        if external {
            relationships.insert(id.to_string(), None);
            continue;
        }
        let targets = attribute_values(element, "Target");
        let Some(target) = targets.first() else {
            continue;
        };
        relationships.insert(id.to_string(), resolve_relationship_target(target));
    }
    Ok(relationships)
}

/// Checks that every picture the body embeds resolves to a relationship that resolves to
/// a part of this package.
///
/// The artifacts checker has to be able to say "the figure is in the file" without
/// judging the image, and this is the structural half of that claim: a `r:embed` that
/// names no relationship, or a relationship whose target is not in the zip, is a document
/// Word offers to repair — not a finished artifact. The picture's bytes are not read here;
/// only that the part is there and is not empty.
pub fn docx_images(package: &[u8]) -> Result<DocxImages, String> {
    let xml = read_text_part(package, DOCUMENT_PART)?;
    let relationships = document_relationships(package)?;
    let stamps = entry_stamps(package)?;
    let mut images = DocxImages::default();
    for tag in scan_tags(&xml) {
        if tag.closing {
            continue;
        }
        let element = &xml[tag.start..tag.end];
        let reference = match tag.name.as_str() {
            // DrawingML: `a:blip r:embed="rId9"` is the picture, and `r:link` a linked one.
            "blip" => attribute_values(element, "embed")
                .first()
                .copied()
                .or_else(|| attribute_values(element, "link").first().copied()),
            // The pre-DrawingML `v:imagedata r:id="rId5"`.
            "imagedata" => attribute_values(element, "id").first().copied(),
            _ => None,
        };
        let Some(relationship_id) = reference else {
            continue;
        };
        images.references += 1;
        let Some(target) = relationships.get(relationship_id) else {
            return Err(format!(
                "the body embeds {relationship_id}, which {RELATIONSHIPS_PART} does not declare"
            ));
        };
        let Some(part) = target else {
            // A linked picture: the reference is real, the bytes are not in this package.
            continue;
        };
        match stamps.get(part) {
            None => {
                return Err(format!(
                    "the body embeds {relationship_id}, whose relationship points at {part}, \
                     which is not in the package"
                ))
            }
            Some(stamp) if stamp.size == 0 => {
                return Err(format!(
                    "the body embeds {relationship_id}, whose relationship points at {part}, \
                     which is empty"
                ))
            }
            Some(_) => {}
        }
        images.media_parts.push(part.clone());
    }
    Ok(images)
}

// ---------------------------------------------------------------------------
// format dispatch
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Format {
    Docx,
    Text(&'static str),
    Pdf,
}

fn format_of(path: &str) -> Result<Format, ToolError> {
    let extension = Path::new(path)
        .extension()
        .map(|extension| extension.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    match extension.as_str() {
        "docx" => Ok(Format::Docx),
        "txt" => Ok(Format::Text("txt")),
        "log" => Ok(Format::Text("log")),
        "md" | "markdown" => Ok(Format::Text("md")),
        "pdf" => Ok(Format::Pdf),
        "doc" => Err(ToolError::invalid_input(
            "legacy .doc is a binary Word format this tool does not read; save it as .docx first",
        )),
        other => Err(ToolError::invalid_input(format!(
            "doc.read reads .docx, .pdf, .txt, .md and .log, not {other:?}; nothing about this \
             format is guessed from the bytes"
        ))),
    }
}

fn failed(summary: impl Into<String>, class: ErrorClass) -> ToolExecution {
    ToolExecution {
        outcome: Outcome::Failed,
        summary: summary.into(),
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: Some(class),
        truncated: false,
        execution_quiescent: true,
        side_effect_started: false,
        details: None,
    }
}

/// A page request: where to start and how much to return.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Page {
    start: usize,
    limit: usize,
}

/// Reads `startChar`/`maxChars` out of the arguments.
///
/// Both are optional and therefore backwards compatible: omitting them is the first
/// page of the default size, which is exactly what `doc.read` returned before paging
/// existed.
fn page_request(arguments: &Value) -> Result<Page, ToolError> {
    let start = match arguments.get("startChar") {
        None | Some(Value::Null) => 0usize,
        Some(value) => {
            let number = value.as_u64().ok_or_else(|| {
                ToolError::invalid_input("startChar must be a non-negative integer")
            })?;
            usize::try_from(number).map_err(|_| {
                ToolError::invalid_input("startChar is larger than this build can address")
            })?
        }
    };
    let limit = match arguments.get("maxChars") {
        None | Some(Value::Null) => MAX_TEXT_CHARS,
        Some(value) => {
            let number = value
                .as_u64()
                .ok_or_else(|| ToolError::invalid_input("maxChars must be a positive integer"))?;
            if number == 0 {
                return Err(ToolError::invalid_input(
                    "maxChars must be at least 1; a zero-sized page can never make progress",
                ));
            }
            usize::try_from(number)
                .unwrap_or(usize::MAX)
                .min(MAX_TEXT_CHARS)
        }
    };
    Ok(Page { start, limit })
}

/// One page of `text`: the characters `[start, start + limit)`, with the offset the
/// next page begins at.
///
/// Paging is by *character*, so a page boundary never splits a multi-byte character;
/// and the page is a plain substring, so concatenating the pages reproduces the whole
/// text exactly — which is the property a model that reads a report in pieces needs.
fn page_of(text: &str, page: Page) -> Result<(String, usize), String> {
    let total = text.chars().count();
    if page.start > total {
        return Err(format!(
            "startChar {} is beyond the end of the text, which is {total} characters long; \
             nothing was read",
            page.start
        ));
    }
    let end = page.start.saturating_add(page.limit).min(total);
    let slice: String = text
        .chars()
        .skip(page.start)
        .take(end - page.start)
        .collect();
    Ok((slice, end))
}

// ---------------------------------------------------------------------------
// doc.read
// ---------------------------------------------------------------------------

#[derive(Default)]
pub struct DocRead {
    /// The host's document backends, in declaration order (W14-D3). Empty is the default and
    /// the old behaviour: the readers in this crate run in this process.
    workers: Vec<DocumentWorker>,
    /// Why a declared worker was not taken. Reported in every answer, never swallowed.
    worker_problem: Option<String>,
}

/// The timeout `doc.read` declares when no worker is behind it.
///
/// Without a worker the old bound stands, because nothing in this process can stop a parse that
/// overruns it. With a worker, the descriptor reports the largest declared worker inactivity
/// window: each batch is bounded by that window (reset by progress frames and output growth),
/// not by a fixed whole-document ceiling.
const DOC_READ_INPROCESS_TIMEOUT_MS: u64 = 10_000;

/// The explicit deadline a caller may attach to a worker-backed read, if it named `timeoutMs`.
///
/// A value this platform's clock cannot represent (including `u64::MAX`) is refused as an
/// invalid argument instead of overflowing `Instant + Duration` later or being dropped.
fn doc_worker_deadline(arguments: &Value) -> Result<Option<Duration>, ToolError> {
    match arguments.get("timeoutMs") {
        None | Some(Value::Null) => Ok(None),
        Some(value) => match value.as_u64() {
            Some(ms) if (1..=crate::doc_worker::DOC_WORKER_MAX_TIMEOUT_MS).contains(&ms) => {
                let deadline = Duration::from_millis(ms);
                if Instant::now().checked_add(deadline).is_none() {
                    return Err(ToolError::invalid_input(format!(
                        "timeoutMs {ms} is too large to be represented as an absolute deadline on \
                         this system; pass a smaller whole number of milliseconds"
                    )));
                }
                Ok(Some(deadline))
            }
            _ => Err(ToolError::invalid_input(format!(
                "timeoutMs must be a whole number of milliseconds in \
                 1..={} as an explicit deadline for the worker-backed read; it is {value}",
                crate::doc_worker::DOC_WORKER_MAX_TIMEOUT_MS
            ))),
        },
    }
}

/// The optional worker continuation cursor: `worker.nextPage` from a previous partial answer.
fn worker_next_page(arguments: &Value) -> Result<Option<u64>, ToolError> {
    match arguments.get("nextPage") {
        None | Some(Value::Null) => Ok(None),
        Some(value) => match value.as_u64() {
            Some(page) if page >= 1 => Ok(Some(page)),
            _ => Err(ToolError::invalid_input(format!(
                "nextPage must be a positive whole page number (the previous partial answer's \
                 worker.nextPage); it is {value}"
            ))),
        },
    }
}

/// A partial worker read that has delivered all received pages and can continue at `next_page`.
#[derive(Clone, Debug)]
struct PendingWorkerCursor {
    revision: String,
    base_char: usize,
    next_page: u64,
}

fn pending_worker_cursors() -> &'static Mutex<BTreeMap<String, PendingWorkerCursor>> {
    static PENDING: OnceLock<Mutex<BTreeMap<String, PendingWorkerCursor>>> = OnceLock::new();
    PENDING.get_or_init(|| Mutex::new(BTreeMap::new()))
}

fn pending_worker_cursor(key: &str) -> Option<PendingWorkerCursor> {
    let map = pending_worker_cursors()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    map.get(key).cloned()
}

fn set_pending_worker_cursor(key: &str, cursor: Option<PendingWorkerCursor>) {
    let mut map = pending_worker_cursors()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    match cursor {
        Some(cursor) => {
            if map.len() >= 256 && !map.contains_key(key) {
                if let Some(oldest) = map.keys().next().cloned() {
                    map.remove(&oldest);
                }
            }
            map.insert(key.to_string(), cursor);
        }
        None => {
            map.remove(key);
        }
    }
}

impl DocRead {
    /// The reader with the host's declared document backends.
    pub fn with_workers(workers: Vec<DocumentWorker>, worker_problem: Option<String>) -> DocRead {
        DocRead {
            workers,
            worker_problem,
        }
    }

    /// Reads one document through the first declared worker that claims its format.
    ///
    /// The worker is driven page-batch by page-batch (an empty first request lets the worker
    /// choose the first batch, then its `nextPage` cursor names each following batch, sized to
    /// the worker's `max_pages`). Each batch's inactivity window resets on progress, so a
    /// document that takes minutes is fine as long as the worker keeps moving. If a later batch
    /// goes quiet after pages have already been received, those pages are returned with a
    /// partial reason instead of failing the whole read; only a batch that yields no page at
    /// all is a failure.
    ///
    /// Returns the problems of every attempt when no worker answered: the caller then reads the
    /// file in this process (what it always did) and reports why the worker was not used. A
    /// broken declaration must cost the user nothing but a line of diagnosis.
    fn read_in_worker(
        &self,
        format: &str,
        path: &str,
        sha256: &str,
        cancel: &CancelToken,
        explicit_deadline: Option<Duration>,
        resume_from: Option<u64>,
    ) -> Result<WorkerRead, WorkerReadFailure> {
        let started = Instant::now();
        let explicit_at = match explicit_deadline {
            Some(deadline) => {
                Some(
                    started
                        .checked_add(deadline)
                        .ok_or_else(|| WorkerReadFailure {
                            ran: true,
                            problems: vec![format!(
                        "timeoutMs {} is too large to be represented as an absolute deadline on \
                         this system; no worker was started",
                        deadline.as_millis()
                    )],
                        })?,
                )
            }
            None => None,
        };
        let mut problems: Vec<String> = Vec::new();
        let mut ran = false;
        if let Some(problem) = &self.worker_problem {
            problems.push(problem.clone());
        }
        let candidates: Vec<DocumentWorker> = self
            .workers
            .iter()
            .filter(|worker| worker.handles(format))
            .cloned()
            .collect();
        for worker in candidates {
            match read_worker_batches(&worker, path, sha256, cancel, explicit_at, resume_from) {
                Ok((reply, partial_reason)) => {
                    if format == "docx" && reply.document.is_none() {
                        problems.push(format!(
                            "the {} worker answered a .docx with no document structure \
                             (paragraphs/tables); reading it there would silently drop facts this \
                             tool reports",
                            worker.label
                        ));
                        continue;
                    }
                    if reply.pages.is_empty() {
                        problems.push(format!(
                            "the {} worker answered no pages for {path}",
                            worker.label
                        ));
                        continue;
                    }
                    return Ok(WorkerRead {
                        worker,
                        reply,
                        partial_reason,
                    });
                }
                Err(failure) => {
                    if failure.started {
                        // It ran and did not answer: that is a failure to read the file, not a
                        // missing capability. Falling back would re-do the same work in this
                        // process — with no deadline that can stop it, which is the defect the
                        // worker exists to remove.
                        ran = true;
                        problems.push(format!("{} worker: {}", worker.label, failure.reason));
                        return Err(WorkerReadFailure { ran, problems });
                    }
                    problems.push(format!("{} worker: {}", worker.label, failure.reason));
                }
            }
        }
        if problems.is_empty() {
            problems.push(format!(
                "no document worker declares the format {format:?}, so this file was read in \
                 this process"
            ));
        }
        Err(WorkerReadFailure { ran, problems })
    }
}

/// The result of driving one worker across its page batches.
struct WorkerRead {
    worker: DocumentWorker,
    reply: DocumentReply,
    partial_reason: Option<String>,
}

/// Drives one declared worker over a document in page batches, accumulating pages.
///
/// The first request names no pages so the worker chooses the first batch; its `nextPage`
/// cursor then names the start of each following batch, which is sized to `worker.max_pages`.
/// All batches share one live [`crate::doc_worker::WorkerSession`] so the helper process is
/// started (and parses) once rather than per batch; stdin is closed and the process reaped on
/// normal completion, or its tree stopped on timeout/cancel. A caller resuming a partial read
/// passes `resume_from` so the first request starts at that cursor instead of page one.
/// The returned reason is `Some` only when the worker stopped making progress after at least
/// one page had been received: the accumulated pages are still usable and the caller returns
/// them with `hasMore`/a cursor.
fn read_worker_batches(
    worker: &DocumentWorker,
    path: &str,
    sha256: &str,
    cancel: &CancelToken,
    explicit_at: Option<Instant>,
    resume_from: Option<u64>,
) -> Result<(DocumentReply, Option<String>), crate::doc_worker::DocWorkerFailure> {
    let mut combined = DocumentReply {
        status: "ok".to_string(),
        pages: Vec::new(),
        worker_version: String::new(),
        capabilities: WorkerCapabilities::default(),
        next_page: None,
        elapsed_ms: 0,
        process_exit: None,
        progress: Vec::new(),
        document: None,
    };
    let mut next_pages: Vec<u64> = match resume_from {
        Some(cursor) => {
            let end = cursor.saturating_add(worker.max_pages as u64);
            if end > cursor {
                (cursor..end).collect()
            } else {
                vec![cursor]
            }
        }
        None => Vec::new(),
    };
    let mut session: Option<crate::doc_worker::WorkerSession> = None;
    loop {
        if cancel.is_cancelled() {
            if let Some(active) = session.as_mut() {
                active.stop();
            }
            return Err(crate::doc_worker::DocWorkerFailure {
                class: ErrorClass::Cancelled,
                reason: "the turn was cancelled before the document worker was started".to_string(),
                started: true,
            });
        }
        if let Some(deadline) = explicit_at {
            let expired = match deadline.checked_duration_since(Instant::now()) {
                Some(remaining) => remaining.is_zero(),
                None => true,
            };
            if expired {
                let reason = format!(
                    "the explicit deadline expired before the worker could read the next page \
                     batch ({} pages already received)",
                    combined.pages.len()
                );
                if !combined.pages.is_empty() && !cancel.is_cancelled() {
                    combined.status = "partial".to_string();
                    combined.next_page = next_pages.first().copied();
                    if let Some(active) = session.as_mut() {
                        combined.process_exit = active.stop().or(combined.process_exit);
                    }
                    return Ok((combined, Some(reason)));
                }
                if let Some(active) = session.as_mut() {
                    active.stop();
                }
                return Err(crate::doc_worker::DocWorkerFailure {
                    class: ErrorClass::Timeout,
                    reason: format!("doc.read: {reason}"),
                    started: true,
                });
            }
        }
        let request = DocumentRequest {
            operation: "read_pages".to_string(),
            path: path.to_string(),
            sha256: sha256.to_string(),
            pages: next_pages.clone(),
            // `auto`: a page with no text layer is rendered and recognised. The user asked
            // for the document to be read, which is the intent OCR serves; asking again per
            // page would make them answer the same question every five pages.
            ocr: "auto".to_string(),
            dpi: 150,
            max_pixels_per_page: 8_000_000,
        };
        if session.is_none() {
            session = Some(crate::doc_worker::WorkerSession::open(worker)?);
        }
        let active = session.as_mut().expect("session was just opened");
        match active.request(worker, &request, cancel, explicit_at) {
            Ok(reply) => {
                let before = combined.pages.len();
                for page in reply.pages {
                    if !combined
                        .pages
                        .iter()
                        .any(|existing| existing.page == page.page)
                    {
                        combined.pages.push(page);
                    }
                }
                combined.status = reply.status;
                combined.worker_version = reply.worker_version;
                combined.capabilities = reply.capabilities;
                if reply.document.is_some() {
                    combined.document = reply.document;
                }
                combined.elapsed_ms = combined.elapsed_ms.saturating_add(reply.elapsed_ms);
                combined.progress = reply.progress;
                match reply.next_page {
                    None => {
                        combined.next_page = None;
                        let exit = session.as_mut().and_then(|active| active.finish());
                        combined.process_exit = exit.or(Some(0));
                        return Ok((combined, None));
                    }
                    Some(0) => {
                        if let Some(active) = session.as_mut() {
                            active.stop();
                        }
                        return Err(crate::doc_worker::DocWorkerFailure {
                            class: ErrorClass::ExternalError,
                            reason: format!(
                                "doc.read: the {} worker answered nextPage 0, but page numbers \
                                 are 1-based",
                                worker.label
                            ),
                            started: true,
                        });
                    }
                    Some(next) => {
                        if combined.pages.len() == before {
                            if let Some(active) = session.as_mut() {
                                active.stop();
                            }
                            return Err(crate::doc_worker::DocWorkerFailure {
                                class: ErrorClass::ExternalError,
                                reason: format!(
                                    "doc.read: the {} worker answered nextPage {next} without \
                                     adding a page; the batch made no progress",
                                    worker.label
                                ),
                                started: true,
                            });
                        }
                        combined.next_page = Some(next);
                        let end = next.saturating_add(worker.max_pages as u64);
                        next_pages = if end > next {
                            (next..end).collect()
                        } else {
                            vec![next]
                        };
                    }
                }
            }
            Err(failure) => {
                if failure.class == ErrorClass::Timeout
                    && !combined.pages.is_empty()
                    && !cancel.is_cancelled()
                {
                    combined.status = "partial".to_string();
                    combined.next_page = request.pages.first().copied();
                    if let Some(active) = session.as_mut() {
                        combined.process_exit = active.stop().or(combined.process_exit);
                    }
                    return Ok((combined, Some(failure.reason)));
                }
                if let Some(active) = session.as_mut() {
                    active.stop();
                }
                return Err(failure);
            }
        }
    }
}

/// Why a worker read did not happen, and whether any worker actually ran.
///
/// The distinction is the whole point: a declaration this build cannot start costs the user
/// nothing (the in-process readers still run, and the answer says why the worker was not used),
/// while a worker that started and died or timed out **is** the answer — retrying the same parse
/// in this process would be the unbounded work the worker was added to stop.
struct WorkerReadFailure {
    ran: bool,
    problems: Vec<String>,
}

impl Tool for DocRead {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "doc.read".to_string(),
            implementation_version: DOC_READ_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: self
                .workers
                .iter()
                .map(|worker| worker.timeout_ms)
                .max()
                .unwrap_or(DOC_READ_INPROCESS_TIMEOUT_MS),
            max_output_bytes: 128 * 1024,
            approval_requirement: ApprovalRequirement::None,
            description:
                "Read .docx (paragraphs/tables), .pdf, or UTF-8 .txt/.md/.log; reports source \
                          format and structure. Long documents page via `startChar`/`maxChars`, \
                          continue with `nextStartChar`/`hasMore`. PDFs read page by page: \
                          `pages[]` gives each page basis \
                          (`text_layer`/`ocr_text`/`empty_page`/`unreadable`); recognized pages \
                          name rendered image. Without renderer/OCR, scanned pages return \
                          `textEmpty: true`, `ocr.available: false` and reason — never empty. \
                          Worker reads page batches under inactivity window reset on progress; \
                          `timeoutMs` sets deadline; received pages return `hasMore` if stalled."
                    .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": crate::PATH_PARAM_DESCRIPTION},
                    "startChar": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Character offset; omit for first page, then pass \
                                        previous `nextStartChar`."
                    },
                    "maxChars": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Max chars this page; omit for default. Capped at \
                                        one-answer size, so `chars` may be smaller."
                    },
                    "timeoutMs": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Optional absolute deadline for worker read, ms; else \
                                        batches use worker inactivity window, reset on \
                                        progress/output."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = absolute_argument(arguments, "path", ctx)?;
        format_of(&path)?;
        page_request(arguments)?;
        worker_next_page(arguments)?;
        doc_worker_deadline(arguments)?;
        // A read takes the workspace fence (the permission layer denies it as
        // `HG-READ-SCOPE`); refusing here names the reason.
        ensure_inside_workspace(&path, ctx)?;
        let observation = observe_file(&path);
        if observation.version_state != VersionState::Present {
            return Err(ToolError::invalid_input(format!(
                "{} does not exist or is not readable",
                observation.normalized
            )));
        }
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let now = observe_file(&observation.normalized);
        if now.version_state != VersionState::Present {
            return Ok(RecheckOutcome::mismatch(MismatchClass::TargetRemoved));
        }
        Ok(RecheckOutcome {
            matched: now.version == observation.version,
            mismatch_class: if now.version == observation.version {
                None
            } else {
                Some(MismatchClass::ContentChanged)
            },
            observed_version: now.version,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(observation) = &prepared.observation else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no target observed");
            };
            let Ok(format) = format_of(&observation.normalized) else {
                return failed(
                    format!(
                        "{} is not a format doc.read understands",
                        observation.normalized
                    ),
                    ErrorClass::InvalidInput,
                );
            };
            let bytes = match read_input(&observation.normalized) {
                Ok(bytes) => bytes,
                Err(error) => return failed(error.message(), error.class()),
            };
            let byte_len = bytes.len();
            let revision = sha256_digest(&bytes);
            let explicit_deadline = match doc_worker_deadline(&prepared.arguments) {
                Ok(deadline) => deadline,
                Err(error) => return failed(error.message, ErrorClass::InvalidInput),
            };
            let mut page = match page_request(&prepared.arguments) {
                Ok(page) => page,
                Err(error) => {
                    return failed(error.message, ErrorClass::InvalidInput);
                }
            };
            let requested_next_page = match worker_next_page(&prepared.arguments) {
                Ok(cursor) => cursor,
                Err(error) => return failed(error.message, ErrorClass::InvalidInput),
            };
            let pending_key = crate::read_ledger::key(&ctx, &observation.normalized);
            let pending_cursor =
                pending_worker_cursor(&pending_key).filter(|cursor| cursor.revision == revision);
            let start_char_given = !matches!(
                prepared.arguments.get("startChar"),
                None | Some(Value::Null)
            );
            let resume_cursor = match requested_next_page {
                Some(cursor) => {
                    if !start_char_given {
                        if let Some(pending) = pending_cursor
                            .as_ref()
                            .filter(|pending| pending.next_page == cursor)
                        {
                            page.start = pending.base_char;
                        }
                    }
                    Some(cursor)
                }
                None => pending_cursor
                    .as_ref()
                    .filter(|pending| pending.base_char == page.start)
                    .map(|pending| pending.next_page),
            };
            let format_label = match &format {
                Format::Pdf => "pdf",
                Format::Docx => "docx",
                Format::Text(name) => *name,
            };
            // W14-D3: the long parses leave this process when the host declared a worker.
            // `spawn_blocking` has no cancel hook, so a deadline or a cancelled turn could not
            // stop the work it had started (B07, `H0-FIX-W5A-2026-11-15.md` §④). A worker is a
            // real process in a job object: killing it is what makes the deadline true. When no
            // worker answers, the read happens here exactly as it always did, and the answer
            // says why the worker was not used.
            let mut worker_problems: Vec<String> = Vec::new();
            let worker_read = if matches!(format, Format::Pdf | Format::Docx) {
                // The call waits on a child process, so it runs on the blocking pool and not on a
                // runtime thread: a scanned document can take a minute, and holding an async
                // worker that long would stall everything else this turn does. Cancellation
                // still reaches it — the token is polled inside the call, and that poll is what
                // kills the child.
                let workers = self.workers.clone();
                let problem = self.worker_problem.clone();
                let path = observation.normalized.clone();
                let digest = revision.clone();
                let token = cancel.clone();
                let joined = tokio::task::spawn_blocking(move || {
                    DocRead::with_workers(workers, problem).read_in_worker(
                        format_label,
                        &path,
                        &digest,
                        &token,
                        explicit_deadline,
                        resume_cursor,
                    )
                })
                .await;
                let attempt = match joined {
                    Ok(attempt) => attempt,
                    Err(error) => Err(WorkerReadFailure {
                        ran: false,
                        problems: vec![format!(
                            "the document worker call could not be run: {error}"
                        )],
                    }),
                };
                match attempt {
                    Ok(pair) => Some(pair),
                    Err(failure) => {
                        if cancel.is_cancelled() {
                            return ToolExecution::not_started(
                                ErrorClass::Cancelled,
                                failure.problems.join("; "),
                            );
                        }
                        if failure.ran {
                            return failed(failure.problems.join("; "), ErrorClass::ExternalError);
                        }
                        worker_problems = failure.problems;
                        None
                    }
                }
            } else {
                None
            };
            let (format_name, structured, text, paragraphs, tables) = if let Some(worker_read) =
                worker_read.as_ref()
            {
                let reply = &worker_read.reply;
                let document = reply.document.clone().unwrap_or(Value::Null);
                let mut text = reply.text();
                if matches!(resume_cursor, Some(cursor) if cursor > 1) {
                    // `DocumentReply::text` joins pages with a blank line; resuming at a later
                    // page still starts after the separator that follows the last delivered page,
                    // so the first resumed character sits at the caller's ordinary char cursor.
                    text.insert_str(0, "\n\n");
                }
                (
                    format_label,
                    document
                        .get("structured")
                        .and_then(Value::as_bool)
                        .unwrap_or(matches!(format, Format::Docx)),
                    text,
                    document
                        .get("paragraphs")
                        .and_then(Value::as_u64)
                        .unwrap_or_default() as usize,
                    document
                        .get("tables")
                        .and_then(Value::as_u64)
                        .unwrap_or_default() as usize,
                )
            } else {
                match format {
                    Format::Docx => {
                        let part = match read_part(&bytes, DOCUMENT_PART) {
                            Ok(part) => part,
                            Err(message) => return failed(message, ErrorClass::ExternalError),
                        };
                        let xml = match String::from_utf8(part) {
                            Ok(xml) => xml,
                            Err(error) => {
                                return failed(
                                    format!("{DOCUMENT_PART} is not UTF-8: {error}"),
                                    ErrorClass::ExternalError,
                                )
                            }
                        };
                        match parse_document(&xml) {
                            Ok(document) => (
                                "docx",
                                true,
                                document.text(),
                                document.paragraphs,
                                document.tables,
                            ),
                            Err(message) => return failed(message, ErrorClass::ExternalError),
                        }
                    }
                    Format::Text(name) => match String::from_utf8(bytes.clone()) {
                        Ok(text) => (name, false, text, 0, 0),
                        Err(error) => {
                            return failed(
                                format!("{} is not UTF-8 text: {error}", observation.normalized),
                                ErrorClass::InvalidInput,
                            )
                        }
                    },
                    Format::Pdf => {
                        // A PDF parse is CPU-bound and cannot be cancelled, so it runs on the
                        // blocking pool rather than on the runtime thread every other task of
                        // the turn shares. `catch_unwind` is all the parser offers — there is no
                        // cancel hook to call — which is why the input has its own ceiling.
                        // `pdf_text` owns that catch and turns what it caught into a reason.
                        let payload = bytes;
                        let joined = tokio::task::spawn_blocking(move || {
                            crate::pdf_text::extract_text(&payload)
                        })
                        .await;
                        match joined {
                            Ok(Ok(text)) => ("pdf", false, text, 0, 0),
                            Ok(Err(error)) => {
                                return failed(error.to_string(), ErrorClass::ExternalError)
                            }
                            Err(error) => {
                                return failed(
                                    format!("the PDF parse could not be completed: {error}"),
                                    ErrorClass::InternalError,
                                )
                            }
                        }
                    }
                }
            };
            let resumed = worker_read.is_some() && resume_cursor.is_some();
            let resume_base = if resumed { page.start } else { 0 };
            let resumed_prefix_chars = if matches!(resume_cursor, Some(cursor) if cursor > 1) {
                2
            } else {
                0
            };
            let mut local_page = if resumed {
                Page {
                    start: 0,
                    limit: page.limit,
                }
            } else {
                page
            };
            let local_total_chars = text.chars().count();
            let total_chars = resume_base + local_total_chars;
            // What the worker did, page by page. Every page names its own basis and, when the
            // text was recognised, the digest of the image it was recognised from — so a number
            // delivered from a scan can be traced to a page and a picture.
            let budget = self.descriptor().max_output_bytes as usize;
            let worker_partial = worker_read
                .as_ref()
                .map(|read| read.partial_reason.is_some())
                .unwrap_or(false);
            let worker_has_more = worker_read.as_ref().is_some_and(|read| {
                read.partial_reason.is_some() || read.reply.next_page.is_some()
            });
            // A PDF whose text layer is empty is what a scanned page looks like. That is a
            // different fact from a short document, and the answer carries it as one. A partial
            // worker read whose first received page is empty still has pages to come, so it is
            // returned with its cursor instead of being judged an empty document.
            let text_empty =
                matches!(format, Format::Pdf) && text.trim().is_empty() && !worker_has_more;
            let (mut pages_report, page_starts_report, ocr_report, worker_report) =
                match worker_read.as_ref() {
                    Some(worker_read) => {
                        let worker = &worker_read.worker;
                        let reply = &worker_read.reply;
                        let mut pages = Vec::with_capacity(reply.pages.len());
                        for evidence in &reply.pages {
                            pages.push(json!({
                                "page": evidence.page,
                                "basis": evidence.basis,
                                "chars": evidence.text.chars().count(),
                                "blocks": evidence.blocks,
                                "renderSha256": evidence.render_sha256,
                                "ocrModelDigest": evidence.ocr_model_digest,
                                "width": evidence.width,
                                "height": evidence.height,
                                "reason": evidence.reason,
                            }));
                        }
                        let starts: Vec<Value> = reply
                            .page_starts()
                            .into_iter()
                            .map(|(page, at)| {
                                json!({
                                    "page": page,
                                    "startChar": resume_base + resumed_prefix_chars + at
                                })
                            })
                            .collect();
                        let recognised = reply.recognised_pages();
                        let unreadable = reply.unreadable_pages();
                        let ocr = json!({
                            "available": reply.capabilities.ocr && reply.capabilities.render,
                            "backend": format!("{} worker", worker.label),
                            "pagesRecognised": recognised,
                            "pagesUnreadable": unreadable,
                            "modelDigest": reply
                                .pages
                                .iter()
                                .find_map(|page| page.ocr_model_digest.clone()),
                            "reason": if recognised > 0 {
                                "these pages had no text layer, so they were rendered and \
                                 recognised locally; the text is OCR output, not native vision"
                                    .to_string()
                            } else if reply.capabilities.ocr && reply.capabilities.render {
                                "no page needed recognition on this run".to_string()
                            } else {
                                format!(
                                    "the {} document worker declares no page renderer and no \
                                     OCR, so a scanned page's content is not reachable through \
                                     it",
                                    worker.label
                                )
                            },
                        });
                        let worker_facts = json!({
                            "backend": "worker",
                            "label": worker.label,
                            "command": worker.command,
                            "workerVersion": reply.worker_version,
                            "processExit": reply.process_exit,
                            "elapsedMs": reply.elapsed_ms,
                            "capabilities": {
                                "textLayer": reply.capabilities.text_layer,
                                "render": reply.capabilities.render,
                                "ocr": reply.capabilities.ocr,
                            },
                            "nextPage": reply.next_page,
                            "partial": worker_read.partial_reason.is_some(),
                            "partialReason": worker_read.partial_reason,
                            "problems": worker_problems,
                        });
                        (Some(pages), starts, ocr, worker_facts)
                    }
                    None => {
                        let ocr = if matches!(format, Format::Pdf) {
                            json!({
                                "available": false,
                                "reason": "this tool extracts the PDF text layer only: it has no \
                                           page renderer and no OCR, so a scanned page's content \
                                           is not reachable through it",
                            })
                        } else {
                            Value::Null
                        };
                        (
                            None,
                            Vec::new(),
                            ocr,
                            json!({
                                "backend": "in-process",
                                "processExit": Value::Null,
                                "problems": worker_problems,
                            }),
                        )
                    }
                };
            // A page may not exceed the budgets on the way to the model, and there are two:
            // the `max_output_bytes` this descriptor declares (bytes, while a page is counted
            // in characters — one CJK character is three bytes), and the character clamp the
            // context layer puts on a tool result. Without this loop a page could be three
            // times the size the descriptor promises, or arrive cut in half with a
            // `nextStartChar` computed from its end — which is how a model gets told to
            // continue past text it never saw. Each pass shrinks the page to what fits and
            // recomputes where the next one starts, so the answer stays usable.
            let mut blocks_checked = false;
            let (report, output) = loop {
                let (page_text, next_start) = match page_of(&text, local_page) {
                    Ok(page) => page,
                    Err(message) => return failed(message, ErrorClass::InvalidInput),
                };
                let returned_chars = page_text.chars().count();
                // `truncated` keeps its old meaning — "this is not the whole document" —
                // and `hasMore` says the same thing in the direction of paging. A partial
                // worker read is also "not the whole document" even when the received pages
                // fully fit the delivered window, so its cursor points at the end of what was
                // received rather than claiming the document ended there.
                let truncated = next_start < local_total_chars
                    || (worker_partial && next_start == local_total_chars);
                let report = json!({
                    "path": observation.normalized,
                    "format": format_name,
                    "structured": structured,
                    "paragraphs": paragraphs,
                    "tables": tables,
                    "bytes": byte_len,
                    "chars": returned_chars,
                    "totalChars": total_chars,
                    "startChar": resume_base + local_page.start,
                    "nextStartChar": if truncated {
                        Some(resume_base + next_start)
                    } else {
                        None
                    },
                    "hasMore": truncated,
                    "truncated": truncated,
                    "text": page_text,
                    // An empty extraction is a fact about the file, not an empty document:
                    // a scanned page carries its content as pixels, and this tool has no
                    // renderer and no OCR. Saying so is what stops "the text is empty" from
                    // being read as "the document says nothing".
                    "textEmpty": text_empty,
                    "sourceSha256": revision,
                    // Which code read this file, and what each page it delivered rests on.
                    "worker": worker_report,
                    "pages": pages_report,
                    "pageStarts": page_starts_report,
                    "ocr": ocr_report,
                    "note": match format {
                        Format::Pdf => Some(
                            "PDF text is extracted as a flat stream: page breaks are not \
                             paragraphs and table layout is not preserved."
                        ),
                        _ => None,
                    },
                });
                let output = serde_json::to_vec(&report).unwrap_or_default();
                // The envelope is measured in characters, because that is what the delivery
                // layer counts: a UTF-8 character has one non-continuation byte, so counting
                // those is the same number without decoding the JSON again.
                let delivered_chars = output.iter().filter(|byte| **byte & 0xC0 != 0x80).count();
                if output.len() <= budget && delivered_chars <= DELIVERED_TOOL_TEXT_CHARS {
                    break (report, output);
                }
                if !blocks_checked {
                    blocks_checked = true;
                    let mut removed = false;
                    for evidence in pages_report.iter_mut().flatten() {
                        let count = evidence["blocks"].as_array().map_or(0, Vec::len);
                        if count > 0 {
                            evidence["blocks"] = Value::Null;
                            evidence["blocksOmitted"] = json!(count);
                            removed = true;
                        }
                    }
                    if removed {
                        continue;
                    }
                }
                if returned_chars <= 1 {
                    return failed(
                        "this doc.read page cannot fit the delivery budget even with minimal text. \
                         Split the source into smaller files (for a PDF, fewer pages per file) \
                         and read one part at a time; no continuation cursor was issued.",
                        ErrorClass::ExternalError,
                    );
                }
                // Both measures are monotone in the page length, so scaling by the worse
                // overshoot lands close in one step; `.max(1)` and the strict decrease keep
                // it finite.
                let by_bytes =
                    (returned_chars as u128 * budget as u128) / output.len().max(1) as u128;
                let by_chars = (returned_chars as u128 * DELIVERED_TOOL_TEXT_CHARS as u128)
                    / delivered_chars.max(1) as u128;
                let next_limit = (by_bytes.min(by_chars) as usize)
                    .min(returned_chars - 1)
                    .max(1);
                local_page = Page {
                    start: local_page.start,
                    limit: next_limit,
                };
            };
            let returned_chars = report["chars"].as_u64().unwrap_or_default();
            let truncated = report["hasMore"].as_bool().unwrap_or(false);
            let report_next = report["nextStartChar"].as_u64();
            let delivered_received_end =
                truncated && report_next == Some((resume_base + local_total_chars) as u64);
            let pending_cursor = if worker_partial && delivered_received_end {
                worker_read
                    .as_ref()
                    .and_then(|read| read.reply.next_page)
                    .map(|next_page| PendingWorkerCursor {
                        revision: revision.clone(),
                        base_char: resume_base + local_total_chars,
                        next_page,
                    })
            } else {
                None
            };
            set_pending_worker_cursor(&pending_key, pending_cursor);
            // The revision the read records is the whole file's digest, which is
            // what doc.replace later compares against to catch a stale edit.
            read_ledger::remember_revision(
                &ctx,
                &observation.normalized,
                revision.clone(),
                truncated,
            );
            let delivered_start = report["startChar"].as_u64().unwrap_or_default();
            let mut execution = ToolExecution::succeeded(
                format!(
                    "read {format_name} {} ({returned_chars} of {total_chars} chars, from \
                     {}); structured={structured}",
                    observation.normalized, delivered_start,
                ),
                output,
            );
            if let Some(reason) = worker_read
                .as_ref()
                .and_then(|read| read.partial_reason.as_ref())
            {
                execution.summary.push_str(&format!(
                    "; partial worker read: {reason} — returning the pages received so far \
                     with a continuation cursor"
                ));
            }
            if text_empty {
                // Not a successful read of an empty document: the extraction found no text
                // layer, and this tool cannot say what the pages hold. The structured facts
                // in the answer say exactly that, so the model can stop instead of paging
                // through an emptiness it reads as content.
                execution.outcome = Outcome::Failed;
                execution.error_class = Some(ErrorClass::ExternalError);
                execution.summary = format!(
                    "{} has no extractable text layer ({} byte(s) of PDF, {} character(s) of \
                     text): this is what a scanned page looks like. This tool has no page \
                     renderer and no OCR, so its content cannot be read here — do not treat \
                     the empty `text` as an empty document.",
                    observation.normalized, byte_len, total_chars
                );
            }
            execution.truncated = truncated;
            execution.side_effect_started = false;
            execution
        })
    }
}

// ---------------------------------------------------------------------------
// doc.replace
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum DocOperation {
    /// Replace text that already exists (the original behaviour).
    ReplaceText,
    /// Insert new paragraphs after an anchor paragraph: the "write the body under
    /// this heading" case, which no string replacement can express.
    InsertParagraphs,
    /// Write into an empty table cell, addressed by coordinates or by the label in
    /// the cell next to it.
    FillCell,
    /// Insert a real picture — a DrawingML paragraph, a relationship and a media part —
    /// after an anchor paragraph. No string replacement can produce one: the picture is
    /// not text, and the parts it needs do not exist until something writes them.
    InsertImage,
}

impl DocOperation {
    fn from_arguments(arguments: &Value) -> Result<DocOperation, ToolError> {
        match arguments.get("operation") {
            None | Some(Value::Null) => Ok(DocOperation::ReplaceText),
            Some(Value::String(name)) => match name.as_str() {
                "replaceText" => Ok(DocOperation::ReplaceText),
                "insertParagraphs" => Ok(DocOperation::InsertParagraphs),
                "fillCell" => Ok(DocOperation::FillCell),
                "insertImage" => Ok(DocOperation::InsertImage),
                other => Err(ToolError::invalid_input(format!(
                    "operation {other:?} is not one doc.replace performs; use replaceText, \
                     insertParagraphs, fillCell or insertImage"
                ))),
            },
            Some(_) => Err(ToolError::invalid_input("operation must be a string")),
        }
    }

    fn name(&self) -> &'static str {
        match self {
            DocOperation::ReplaceText => "replaceText",
            DocOperation::InsertParagraphs => "insertParagraphs",
            DocOperation::FillCell => "fillCell",
            DocOperation::InsertImage => "insertImage",
        }
    }
}

/// A label is a name, not a sentence: anything longer than this is prose that happens to
/// hold a colon, and prose is not a field.
const LABEL_MAX_CHARS: usize = 20;

/// Punctuation that turns the text before a colon into a sentence or a line of code
/// instead of a field label: the full-width sentence marks belong to prose, the ASCII
/// delimiters to code and markup. Brackets a label really uses — `实验时间（天）` — are
/// deliberately absent.
const NOT_A_LABEL: &str = "。，、；？！…—“”‘’「」《》<>\"'`\\/*+=|&^$@!?#~(),{}[]%;";

/// The label a paragraph starts with: the text before its first colon, when that text
/// reads as a label. `None` for a paragraph with no colon at all — that is body text —
/// and `None` for a prefix that is a sentence or a line of code, so a colon inside prose
/// or code does not switch the layout guard on.
fn field_label(paragraph: &str) -> Option<&str> {
    let colon = paragraph.find([':', '：'])?;
    let label = &paragraph[..colon];
    if label.trim().is_empty() || label.chars().count() > LABEL_MAX_CHARS {
        return None;
    }
    if label
        .chars()
        .any(|character| character.is_control() || NOT_A_LABEL.contains(character))
    {
        return None;
    }
    Some(label.trim_end())
}

/// Every run of two or more whitespace characters, in order: the alignment a field
/// line is built out of. One space is a word break; two are a blank held open.
fn whitespace_runs(text: &str) -> Vec<&str> {
    let mut runs = Vec::new();
    let mut start = 0usize;
    let mut width = 0usize;
    for (index, character) in text.char_indices() {
        if character.is_whitespace() {
            if width == 0 {
                start = index;
            }
            width += 1;
        } else {
            if width >= 2 {
                runs.push(&text[start..index]);
            }
            width = 0;
        }
    }
    if width >= 2 {
        runs.push(&text[start..]);
    }
    runs
}

/// Whether each run of `old` still appears, in the same order, in `new`.
fn keeps_whitespace_runs(old: &str, new: &str) -> bool {
    let mut rest = new;
    for run in whitespace_runs(old) {
        let Some(at) = rest.find(run) else {
            return false;
        };
        rest = &rest[at + run.len()..];
    }
    true
}

/// How the runs read in a refusal, so the caller sees what is being lost: `2xU+0020`.
fn describe_runs(runs: &[&str]) -> String {
    runs.iter()
        .map(|run| {
            let width = run.chars().count();
            match run.chars().next() {
                Some(character) if run.chars().all(|other| other == character) => {
                    format!("{width}xU+{:04X}", character as u32)
                }
                _ => format!("{width} mixed whitespace characters"),
            }
        })
        .collect::<Vec<_>>()
        .join(", ")
}

/// The alignment a replacement would take away, when it would take any.
struct LayoutLoss {
    /// The field label of the line the match lands in.
    label: String,
    /// The runs of whitespace `oldText` carries, described: `2xU+0020`.
    removed_runs: String,
    /// The 0-based paragraph the match lands in.
    paragraph: usize,
}

/// What the replacement would cost the layout, or `None` when it costs nothing.
///
/// A replacement that keeps `oldText` inside `newText` removes nothing, and a paragraph
/// with no field label is body text: neither is ever a loss.
fn field_layout_loss(
    layout: &Layout,
    old: &str,
    new: &str,
    selector: Selector,
) -> Option<LayoutLoss> {
    if new.contains(old) {
        return None;
    }
    let runs = whitespace_runs(old);
    if runs.is_empty() || keeps_whitespace_runs(old, new) {
        return None;
    }
    let hits = match select_hits(find_hits(layout, old), selector) {
        Ok(hits) => hits,
        // A phrase that occurs more often than the selector names is refused by the edit
        // itself, with the count the caller needs to choose from; the layout is not what
        // that call is missing.
        Err(_) => return None,
    };
    let mut seen: Vec<usize> = Vec::new();
    for hit in hits {
        if seen.contains(&hit.paragraph) {
            continue;
        }
        seen.push(hit.paragraph);
        if let Some(label) = layout
            .paragraphs
            .get(hit.paragraph)
            .and_then(|paragraph| field_label(&paragraph.text))
        {
            return Some(LayoutLoss {
                label: label.to_string(),
                removed_runs: describe_runs(&runs),
                paragraph: hit.paragraph,
            });
        }
    }
    None
}

/// The layout protection: the runs of two or more spaces that hold a field's blanks open
/// must survive the replacement.
///
/// A field line is built out of those runs — `实验时间：          年       月         日` —
/// and two shapes of edit take them away. Naming the whole line and sending a whole line
/// back retypes it: the real run rewrote `实验时间：  年 月 日` as `实验时间：2026年…` when
/// the value was the only thing that had to change. Naming just the spaced-out blank and
/// sending a value back does the same thing one fragment over: that fragment holds no
/// colon, so a guard that only read `oldText` saw nothing to protect and 26 alignment
/// characters left the document. The paragraph a match lands in is what says whether its
/// runs are alignment, so the guard asks the layout, not only the strings.
///
/// By default it is refused with nothing written, and the call that does work — name the
/// part that changes, `年` -> `2026年` — is pointed at in the refusal. `reflow: true` is
/// the caller saying the line really is being re-laid-out; the replacement then runs and
/// the answer states which runs went. Both halves matter: a guard with no way through
/// forces the model into an unauditable script, and a guard that can be waved through
/// silently is not a guard.
fn check_field_layout(
    layout: &Layout,
    old: &str,
    new: &str,
    selector: Selector,
    reflow: bool,
) -> Result<Option<LayoutLoss>, ToolError> {
    let Some(loss) = field_layout_loss(layout, old, new, selector) else {
        return Ok(None);
    };
    if reflow {
        return Ok(Some(loss));
    }
    Err(ToolError::invalid_input(format!(
        "oldText carries the alignment whitespace of the field line \"{label}\" ({spacing}), \
         and newText drops it. Nothing was written: those runs hold the field's blanks open, \
         so a replacement that removes them retypes the line they align. Fill the value in \
         place instead — oldText \"北京\", newText \"上海\" — and fill a spaced blank the same \
         way: oldText \"年\", newText \"2026年\" keeps every run around it. If the whole line \
         really is meant to be re-laid-out, send `reflow: true` with it: the answer then \
         reports which runs the replacement removed from the first affected field line.",
        label = loss.label,
        spacing = loss.removed_runs,
    )))
}

/// The layout a call is checked against: the paragraphs of the document as it stands on
/// disk, scanned with the same machinery the edit matches with.
///
/// `None` when the package cannot be opened or parsed here. That is not a hole: the edit
/// reads the package again and refuses a target it cannot read, with the reason — a guard
/// with no paragraphs to inspect would only repeat that report one step earlier.
fn layout_for_guard(path: &str) -> Option<Layout> {
    let package = read_input(path).ok()?;
    let part = read_part(&package, DOCUMENT_PART).ok()?;
    let xml = String::from_utf8(part).ok()?;
    Some(scan_layout(&xml))
}

fn string_argument(arguments: &Value, name: &str) -> Result<String, ToolError> {
    arguments
        .get(name)
        .and_then(|value| value.as_str())
        .map(str::to_string)
        .ok_or_else(|| ToolError::invalid_input(format!("{name} must be a string")))
}

fn unsigned_argument(arguments: &Value, name: &str) -> Result<Option<usize>, ToolError> {
    match arguments.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(value) => {
            let number = value.as_u64().ok_or_else(|| {
                ToolError::invalid_input(format!("{name} must be a non-negative integer"))
            })?;
            Ok(Some(usize::try_from(number).unwrap_or(usize::MAX)))
        }
    }
}

/// `occurrence` / `all`: how a caller names the match it means when a phrase occurs
/// more than once.
fn selector_from(arguments: &Value) -> Result<Selector, ToolError> {
    let occurrence = unsigned_argument(arguments, "occurrence")?;
    let all = match arguments.get("all") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(value)) => *value,
        Some(_) => return Err(ToolError::invalid_input("all must be a boolean")),
    };
    match (occurrence, all) {
        (Some(_), true) => Err(ToolError::invalid_input(
            "occurrence and all name different edits; pass only one of them",
        )),
        (Some(number), false) => {
            if number == 0 {
                return Err(ToolError::invalid_input(
                    "occurrence counts from 1; 0 names no match",
                ));
            }
            Ok(Selector::Nth(number))
        }
        (None, true) => Ok(Selector::All),
        (None, false) => Ok(Selector::Unique),
    }
}

fn cell_target_from(arguments: &Value) -> Result<CellTarget, ToolError> {
    let label = match arguments.get("label") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) => {
            if text.trim().is_empty() {
                return Err(ToolError::invalid_input("label must not be empty"));
            }
            Some(text.clone())
        }
        Some(_) => return Err(ToolError::invalid_input("label must be a string")),
    };
    let table = unsigned_argument(arguments, "table")?;
    let row = unsigned_argument(arguments, "row")?;
    let column = unsigned_argument(arguments, "column")?;
    let coordinates = (table, row, column);
    let offset = unsigned_argument(arguments, "labelOffset")?.unwrap_or(1);
    match (label, coordinates) {
        (Some(label), (None, None, None)) => Ok(CellTarget::Label { label, offset }),
        (None, (Some(table), Some(row), Some(column))) => {
            Ok(CellTarget::Coordinates { table, row, column })
        }
        (None, _) => Err(ToolError::invalid_input(
            "fillCell needs either `table`, `row` and `column` together, or a `label` naming the \
             cell beside the target",
        )),
        (Some(_), _) => Err(ToolError::invalid_input(
            "fillCell takes either `label` or the coordinates, not both",
        )),
    }
}

/// What one call plans to do to the package, before the file is touched.
struct Plan {
    edits: Vec<TextEdit>,
    /// How many paragraphs the document must gain.
    paragraph_delta: usize,
    /// Text that must be in the document after the edit; empty means "nothing to
    /// prove beyond the structure".
    probe: String,
    /// XML that must be in `word/document.xml` after the edit: the proof for an operation
    /// that adds no text (a picture), where the text probe has nothing to look for.
    xml_probe: String,
    /// The paragraph the report points at.
    paragraph_index: usize,
    runs_touched: usize,
    summary: String,
    match_summary: Option<String>,
    details: Value,
    /// The parts this operation rewrites besides `word/document.xml`, and the parts it
    /// adds. Empty for every text operation, which is what makes their promise — every
    /// other part byte for byte — the package-level check it was.
    package: PackagePatch,
}

/// The parts an operation changes besides the document part, named in advance so the
/// write path can prove it changed nothing else.
#[derive(Clone, Debug, Default)]
struct PackagePatch {
    /// Whole parts replaced, by part name, with their new bytes.
    replaced: Vec<(String, Vec<u8>)>,
    /// Parts that did not exist before, by part name, with their bytes.
    added: Vec<(String, Vec<u8>)>,
}

/// The two ways `fillCell` may name its target, as the examples the model reads. They are
/// constants rather than prose so a test can run them through `prepare`: an example the
/// tool would refuse teaches the wrong call faster than no example at all.
const FILL_CELL_BY_LABEL_EXAMPLE: &str = r#"{"path":"C:/work/report.docx","operation":"fillCell","label":"学生姓名：","newText":"张三"}"#;
const FILL_CELL_BY_COORDINATES_EXAMPLE: &str = r#"{"path":"C:/work/report.docx","operation":"fillCell","table":0,"row":2,"column":1,"newText":"张三"}"#;

pub struct DocReplace;

/// Resolves and fences `imagePath` with the same path rules as any other input target, and
/// returns the physical path the operating system will read.
fn resolve_image_path(arguments: &Value, ctx: &ToolContext) -> Result<String, ToolError> {
    let path = absolute_argument(arguments, "imagePath", ctx)?;
    ensure_inside_workspace(&path, ctx)?;
    Ok(crate::resolve_physical(&path))
}

impl Tool for DocReplace {
    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, ToolError> {
        prepared
            .observation
            .clone()
            .map(|target| vec![target])
            .ok_or_else(|| ToolError::invalid_input("no document target observed"))
    }

    fn auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, ToolError> {
        match DocOperation::from_arguments(&prepared.arguments)? {
            DocOperation::InsertImage => {
                let image_path = resolve_image_path(&prepared.arguments, ctx)?;
                Ok(vec![pet_kernel::ports::TargetObservation {
                    normalized: image_path,
                    target_kind: TargetKind::File,
                    version_state: VersionState::Unknown,
                    version: None,
                    object_identity: None,
                }])
            }
            _ => Ok(Vec::new()),
        }
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[pet_kernel::ports::TargetObservation],
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, ToolError> {
        match DocOperation::from_arguments(&prepared.arguments)? {
            DocOperation::InsertImage => {
                let image_path = resolve_image_path(&prepared.arguments, ctx)?;
                let authorized_path = match expected {
                    [only] if only.target_kind == TargetKind::File => only.normalized.as_str(),
                    _ => "<none>",
                };
                if expected.len() != 1
                    || expected[0].target_kind != TargetKind::File
                    || expected[0].normalized.as_str() != image_path.as_str()
                {
                    return Err(ToolError::invalid_input(format!(
                        "the auxiliary image moved from its authorized path {authorized_path} to \
                         {image_path}; refusing before reading it"
                    )));
                }
                Ok(vec![observe_file(&image_path)])
            }
            _ => Ok(Vec::new()),
        }
    }

    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "doc.replace".to_string(),
            implementation_version: DOC_REPLACE_VERSION.to_string(),
            effect_class: EffectClass::Write,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 20_000,
            max_output_bytes: 4 * 1024,
            approval_requirement: ApprovalRequirement::OnMutation,
            description: format!(
                "Edit a read .docx four ways: replace text (across runs), insert paragraphs after \
                 anchor, fill empty cell, insert real picture after anchor. Cell by label — \
                 {by_label} — or coordinates — {by_coordinates} — never both/neither. \
                 insertImage writes real DrawingML + media + relationship (not pasted bytes); \
                 text can't substitute. Other parts copy verbatim. Repeated phrases: `occurrence` \
                 (from doc.read) or `all: true`; count restarts at 1 each call, never advances; \
                 keeping old text leaves the match. Field fill writes value only, never the whole \
                 line. `matchSummary` reports selection + pre-edit total. Independent edits: one \
                 response. Dropping two+ alignment spaces is refused, nothing written: name \
                 changed part (`年` -> `2026年`), or `reflow: true`; `reflow.removedRuns` lists \
                 removed runs for first affected field line.",
                by_label = FILL_CELL_BY_LABEL_EXAMPLE,
                by_coordinates = FILL_CELL_BY_COORDINATES_EXAMPLE,
            ),
            parameters: json!({
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": crate::PATH_PARAM_DESCRIPTION},
                    "operation": {
                        "type": "string",
                        "enum": ["replaceText", "insertParagraphs", "fillCell", "insertImage"],
                        "description": "Default `replaceText` swaps `oldText` for `newText`. \
                                        Field fill: `newText` is only the value, never the whole \
                                        line (reposting loses alignment spacing); dropping two+ \
                                        alignment spaces is refused, nothing written — name only \
                                        changed part, or `reflow: true`. Independent edits: one \
                                        response. `insertParagraphs` adds under `anchorText`; \
                                        `fillCell` fills an empty cell via `label` or \
                                        `table`+`row`+`column` (never both/neither); \
                                        `insertImage` adds picture after `anchorText`."
                    },
                    "oldText": {
                        "type": "string",
                        "description": "replaceText only: exact text as doc.read reported; \
                                        spans runs, not paragraphs. Without `occurrence`/`all: \
                                        true`, matches once; never first implicitly."
                    },
                    "anchorText": {
                        "type": "string",
                        "description": "insertParagraphs/insertImage: exact anchor paragraph \
                                        text (one per line in doc.read); body paragraph only \
                                        (not table cell)."
                    },
                    "imagePath": {
                        "type": "string",
                        "description": "insertImage only: absolute path inside the workspace \
                                        to real PNG/JPEG; format from bytes not extension \
                                        (`.png` holding JPEG inserts JPEG; else refused)."
                    },
                    "width": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": DOC_PAGE_IMAGE_MAX_EDGE_PX,
                        "description": "insertImage only, px at 96 dpi: width. Omit for image \
                                        width; give one of `width`/`height`, other follows aspect \
                                        ratio. Unsized image over figure space (600 x 800 px) \
                                        scales down keeping shape; given size fixed."
                    },
                    "height": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": DOC_PAGE_IMAGE_MAX_EDGE_PX,
                        "description": "insertImage only: height in pixels at 96 dpi; see `width`."
                    },
                    "alt": {
                        "type": "string",
                        "description": "insertImage only: alternate text on drawing, XML-escaped."
                    },
                    "inheritStyle": {
                        "type": "boolean",
                        "description": "insertParagraphs only: copy anchor style/numbering \
                                        too; default false (body under heading stays body). \
                                        Alignment/spacing/indentation always copied."
                    },
                    "table": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "fillCell only with `row`/`column`, no `label`: 0-based \
                                        table index."
                    },
                    "row": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "fillCell only: 0-based row; with `table`/`column`."
                    },
                    "column": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "fillCell only: 0-based column; with `table`/`row`."
                    },
                    "label": {
                        "type": "string",
                        "description": "fillCell only: text of an existing cell; target is \
                                        `labelOffset` cells right in the same row. Use instead of \
                                        `table`/`row`/`column`, not both."
                    },
                    "labelOffset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "fillCell only, default 1; 0 appends to label cell."
                    },
                    "newText": {
                        "type": "string",
                        "description": "Written character for character (no trim/collapse; \
                                        typed spaces arrive). `\\n` = paragraph line break \
                                        (replaceText/fillCell) or new paragraph \
                                        (insertParagraphs). Field fill: value only, never \
                                        whole line — label, spaces, text outside `oldText` \
                                        stay; merged spacing alters formatting. Independent \
                                        edits: one response."
                    },
                    "occurrence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "replaceText only: 1-based match in document order, \
                                        recomputed against current document, never advances past \
                                        replaced matches: with 3 matches, edits removing one and \
                                        creating none make `occurrence: 1` hit first, then first \
                                        of two left, then last. If `newText` still contains \
                                        `oldText` once and order holds (e.g. line added below), \
                                        the count does not shrink: three places need `occurrence: \
                                        1`, `2` and `3`. Numbers from doc.read's structured text. \
                                        `matchSummary`: `replaced occurrence N of M` (M = \
                                        pre-edit total). Never with `all: true`."
                    },
                    "all": {
                        "type": "boolean",
                        "description": "replaceText only: true replaces all matches, never with \
                                        `occurrence`. `matchSummary`: range/total (e.g. \
                                        `replaced occurrences 1-3 of 3`)."
                    },
                    "reflow": {
                        "type": "boolean",
                        "description": "replaceText only: intentional re-layout; may remove \
                                        alignment spaces; default off; `reflow.removedRuns` \
                                        lists removed runs of first affected field line, else \
                                        null."
                    }
                },
                "allOf": [
                    {
                        "if": {"not": {"required": ["operation"]}},
                        "then": {"required": ["oldText", "newText"]}
                    },
                    {
                        "if": {
                            "type": "object",
                            "required": ["operation"],
                            "properties": {"operation": {"const": "fillCell"}}
                        },
                        "then": {
                            "required": ["newText"],
                            "oneOf": [
                                {"required": ["label"]},
                                {"required": ["table", "row", "column"]}
                            ]
                        }
                    },
                    {
                        "if": {
                            "type": "object",
                            "required": ["operation"],
                            "properties": {"operation": {"const": "insertParagraphs"}}
                        },
                        "then": {"required": ["anchorText", "newText"]}
                    },
                    {
                        "if": {
                            "type": "object",
                            "required": ["operation"],
                            "properties": {"operation": {"const": "replaceText"}}
                        },
                        "then": {"required": ["oldText", "newText"]}
                    },
                    {
                        "if": {
                            "type": "object",
                            "required": ["operation"],
                            "properties": {"operation": {"const": "insertImage"}}
                        },
                        "then": {"required": ["anchorText", "imagePath"]}
                    }
                ]
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = absolute_argument(arguments, "path", ctx)?;
        let operation = DocOperation::from_arguments(arguments)?;
        // A replacement is checked against the document it will edit, which is not read
        // until the target is known to be readable and in the session's read set.
        let mut layout_guard: Option<(String, String, Selector)> = None;
        match operation {
            DocOperation::ReplaceText => {
                let new_text = string_argument(arguments, "newText")?;
                let old_text = string_argument(arguments, "oldText")?;
                if old_text.is_empty() {
                    return Err(ToolError::invalid_input("oldText must not be empty"));
                }
                if old_text == new_text {
                    return Err(ToolError::invalid_input(
                        "oldText and newText are identical; this edit would change nothing",
                    ));
                }
                layout_guard = Some((old_text, new_text, selector_from(arguments)?));
            }
            DocOperation::InsertParagraphs => {
                let anchor = string_argument(arguments, "anchorText")?;
                if anchor.trim().is_empty() {
                    return Err(ToolError::invalid_input("anchorText must not be empty"));
                }
                let new_text = string_argument(arguments, "newText")?;
                if new_text.trim().is_empty() {
                    return Err(ToolError::invalid_input(
                        "newText must hold at least one paragraph to insert",
                    ));
                }
            }
            DocOperation::FillCell => {
                let new_text = string_argument(arguments, "newText")?;
                if new_text.trim().is_empty() {
                    return Err(ToolError::invalid_input(
                        "newText must not be empty when filling a cell",
                    ));
                }
                cell_target_from(arguments)?;
            }
            DocOperation::InsertImage => {
                let anchor = string_argument(arguments, "anchorText")?;
                if anchor.trim().is_empty() {
                    return Err(ToolError::invalid_input("anchorText must not be empty"));
                }
                // Resolve and fence the path only. The image bytes are read at execute, after
                // the permission layer and the child scope have checked this auxiliary target;
                // reading here would consume a forbidden file before anyone could refuse it.
                let _image_path = resolve_image_path(arguments, ctx)?;
                let _ = image_arguments(arguments)?.size;
                if !matches!(arguments.get("newText"), None | Some(Value::Null)) {
                    return Err(ToolError::invalid_input(
                        "insertImage writes a picture, not text: `newText` has no place in this \
                         call. The caption of a figure is its own paragraph — write it with \
                         insertParagraphs",
                    ));
                }
            }
        }
        if format_of(&path)? != Format::Docx {
            return Err(ToolError::invalid_input(format!(
                "{path} is not a .docx; doc.replace only edits Word packages (use fs.edit for text)"
            )));
        }
        let observation = observe_file(&path);
        if observation.version_state != VersionState::Present {
            return Err(ToolError::invalid_input(format!(
                "{} does not exist or is not readable",
                observation.normalized
            )));
        }
        if read_ledger::lookup(ctx, &observation.normalized).is_none() {
            return Err(ToolError::invalid_input(format!(
                "doc.replace needs a prior doc.read of {} in this session: read the document, \
                 then take oldText from what it says",
                observation.normalized
            )));
        }
        let reflow = match arguments.get("reflow") {
            None | Some(Value::Null) => false,
            Some(Value::Bool(value)) => *value,
            Some(_) => {
                return Err(ToolError::invalid_input(
                    "reflow must be a boolean: true means the whole field line is being \
                     re-laid-out on purpose, and the answer will report the alignment runs the \
                     replacement removed",
                ))
            }
        };
        if let Some((old_text, new_text, selector)) = layout_guard {
            if let Some(layout) = layout_for_guard(&observation.normalized) {
                check_field_layout(&layout, &old_text, &new_text, selector, reflow)?;
            }
        }
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let now = observe_file(&observation.normalized);
        if now.version_state != VersionState::Present {
            return Ok(RecheckOutcome::mismatch(MismatchClass::TargetRemoved));
        }
        Ok(RecheckOutcome {
            matched: now.version == observation.version,
            mismatch_class: if now.version == observation.version {
                None
            } else {
                Some(MismatchClass::ContentChanged)
            },
            observed_version: now.version,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        self.run(prepared, ctx, cancel, None)
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [pet_kernel::ports::TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        self.run(prepared, ctx, cancel, Some(authorized_auxiliary))
    }
}

impl DocReplace {
    fn run<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: Option<&'a [pet_kernel::ports::TargetObservation]>,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(observation) = &prepared.observation else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no target observed");
            };
            let operation = match DocOperation::from_arguments(&prepared.arguments) {
                Ok(operation) => operation,
                Err(error) => return failed(error.message, error.class),
            };
            let image_path = if matches!(operation, DocOperation::InsertImage) {
                match resolve_image_path(&prepared.arguments, &ctx) {
                    Ok(path) => Some(path),
                    Err(error) => return failed(error.message, error.class),
                }
            } else {
                None
            };
            // Compare the freshly resolved physical path with the authorized path before any
            // content (the document or the image) is read.
            if let Some(path) = image_path.as_deref() {
                if let Some(authorized) = authorized_auxiliary {
                    let expected = match authorized {
                        [only] if only.target_kind == TargetKind::File => {
                            Some(only.normalized.as_str())
                        }
                        _ => None,
                    };
                    if expected != Some(path) {
                        return failed(
                            format!(
                                "the image path changed after it was authorized ({} -> {path}); \
                                 nothing was written",
                                expected.unwrap_or("<none>")
                            ),
                            ErrorClass::InvalidInput,
                        );
                    }
                }
            }
            let new_text = prepared
                .arguments
                .get("newText")
                .and_then(|value| value.as_str())
                .unwrap_or_default()
                .to_string();
            let Some(record) = read_ledger::lookup(&ctx, &observation.normalized) else {
                return ToolExecution::not_started(
                    ErrorClass::InvalidInput,
                    "the document is no longer in this session's read set; read it again",
                );
            };
            let package = match read_input(&observation.normalized) {
                Ok(bytes) => bytes,
                Err(error) => return failed(error.message(), error.class()),
            };
            let current = sha256_digest(&package);
            if current != record.revision {
                return failed(
                    format!(
                        "{} changed since it was read ({} -> {}); nothing was written. Read it \
                         again before replacing text.",
                        observation.normalized,
                        &record.revision[..19.min(record.revision.len())],
                        &current[..19.min(current.len())]
                    ),
                    ErrorClass::InvalidInput,
                );
            }
            let part = match read_part(&package, DOCUMENT_PART) {
                Ok(part) => part,
                Err(message) => return failed(message, ErrorClass::ExternalError),
            };
            let xml = match String::from_utf8(part) {
                Ok(xml) => xml,
                Err(error) => {
                    return failed(
                        format!("{DOCUMENT_PART}: {error}"),
                        ErrorClass::ExternalError,
                    )
                }
            };
            let before = match parse_document(&xml) {
                Ok(document) => document,
                Err(message) => return failed(message, ErrorClass::ExternalError),
            };
            let layout = scan_layout(&xml);
            // When the caller said the line is being re-laid-out, the answer states what that
            // cost. The guard refused it in `prepare`; here the same computation becomes a
            // fact of the result instead of an error, so the removal is visible and auditable
            // rather than hidden in an unrefusable edit.
            let reflow_report = if prepared
                .arguments
                .get("reflow")
                .and_then(|value| value.as_bool())
                .unwrap_or(false)
            {
                let old_text = prepared
                    .arguments
                    .get("oldText")
                    .and_then(|value| value.as_str())
                    .unwrap_or_default()
                    .to_string();
                selector_from(&prepared.arguments)
                    .ok()
                    .and_then(|selector| field_layout_loss(&layout, &old_text, &new_text, selector))
                    .map(|loss| {
                        json!({
                            "label": loss.label,
                            "removedRuns": loss.removed_runs,
                            "paragraph": loss.paragraph,
                        })
                    })
            } else {
                None
            };
            let image = if matches!(operation, DocOperation::InsertImage) {
                let path = image_path
                    .as_deref()
                    .expect("insertImage resolves imagePath during prepare");
                match load_image(path) {
                    Ok(image) => Some(image),
                    Err(message) => return failed(message, ErrorClass::InvalidInput),
                }
            } else {
                None
            };
            if let Some(image) = &image {
                if let Some(authorized) = authorized_auxiliary {
                    let path = image_path.as_deref().unwrap_or_default();
                    let expected = authorized.first();
                    let matches_authorized = expected.is_some_and(|expected| {
                        expected.version.as_deref() == Some(image.sha256.as_str())
                    });
                    if !matches_authorized {
                        let authorized_path = expected
                            .map(|expected| expected.normalized.as_str())
                            .unwrap_or("<none>");
                        let authorized_version = expected
                            .and_then(|expected| expected.version.as_deref())
                            .unwrap_or("unstated");
                        return failed(
                            format!(
                                "the image changed after it was authorized ({authorized_path} :: \
                                 {authorized_version} -> {path} :: {}); nothing was written",
                                image.sha256
                            ),
                            ErrorClass::InvalidInput,
                        );
                    }
                }
            }
            let plan = match plan_operation(
                &xml,
                &package,
                &layout,
                operation,
                &prepared.arguments,
                &new_text,
                image.as_ref(),
            ) {
                Ok(plan) => plan,
                Err(message) => return failed(message, ErrorClass::InvalidInput),
            };
            let edited = apply_edits(&xml, &plan.edits);
            // Everything below happens before the file is touched: a package that
            // would lose a part, or a document whose structure moved in a way this
            // operation did not promise, is not written at all.
            let after = match parse_document(&edited) {
                Ok(document) => document,
                Err(message) => {
                    return failed(
                        format!("the rewritten document does not parse: {message}"),
                        ErrorClass::InternalError,
                    )
                }
            };
            let after_text = after.text();
            let expected = before.paragraphs + plan.paragraph_delta;
            if after.paragraphs != expected || after.tables != before.tables {
                return failed(
                    format!(
                        "the rewrite changed the document's structure ({} -> {} paragraphs, {} -> \
                         {} tables; this operation promised {} -> {} paragraphs); nothing was \
                         written",
                        before.paragraphs,
                        after.paragraphs,
                        before.tables,
                        after.tables,
                        before.paragraphs,
                        expected
                    ),
                    ErrorClass::InternalError,
                );
            }
            if !plan.probe.is_empty() && !after_text.contains(&plan.probe) {
                return failed(
                    "the rewrite did not produce the requested text; nothing was written"
                        .to_string(),
                    ErrorClass::InternalError,
                );
            }
            if !plan.xml_probe.is_empty() && !edited.contains(&plan.xml_probe) {
                return failed(
                    "the rewrite did not put the requested element in the document part; nothing \
                     was written"
                        .to_string(),
                    ErrorClass::InternalError,
                );
            }
            let mut replacements: BTreeMap<String, Vec<u8>> = BTreeMap::new();
            replacements.insert(DOCUMENT_PART.to_string(), edited.into_bytes());
            for (name, bytes) in &plan.package.replaced {
                replacements.insert(name.clone(), bytes.clone());
            }
            let rebuilt = match rebuild_package(&package, &replacements, &plan.package.added) {
                Ok(bytes) => bytes,
                Err(message) => return failed(message, ErrorClass::ExternalError),
            };
            let before_stamps = match entry_stamps(&package) {
                Ok(stamps) => stamps,
                Err(message) => return failed(message, ErrorClass::ExternalError),
            };
            let after_stamps = match entry_stamps(&rebuilt) {
                Ok(stamps) => stamps,
                Err(message) => return failed(message, ErrorClass::ExternalError),
            };
            if after_stamps.len() != before_stamps.len() + plan.package.added.len() {
                return failed(
                    format!(
                        "the package lost or gained parts ({} -> {}, {} new part(s) were \
                         promised); nothing was written",
                        before_stamps.len(),
                        after_stamps.len(),
                        plan.package.added.len()
                    ),
                    ErrorClass::InternalError,
                );
            }
            let mut preserved = 0usize;
            for (name, stamp) in &before_stamps {
                // The parts the operation named are the ones it is allowed to rewrite; a
                // part it did not name is copied through and has to prove it.
                if replacements.contains_key(name) {
                    continue;
                }
                match after_stamps.get(name) {
                    Some(after_stamp) if after_stamp == stamp => preserved += 1,
                    Some(after_stamp) => {
                        return failed(
                            format!(
                                "{name} was not copied faithfully (crc {:#x}/{} -> {:#x}/{}); \
                                 nothing was written",
                                stamp.crc,
                                stamp.compressed,
                                after_stamp.crc,
                                after_stamp.compressed
                            ),
                            ErrorClass::InternalError,
                        )
                    }
                    None => {
                        return failed(
                            format!("{name} disappeared from the package; nothing was written"),
                            ErrorClass::InternalError,
                        )
                    }
                }
            }
            for (name, bytes) in &plan.package.added {
                if !after_stamps.contains_key(name) {
                    return failed(
                        format!("{name} was not added to the package; nothing was written"),
                        ErrorClass::InternalError,
                    );
                }
                match read_part(&rebuilt, name) {
                    Ok(read) if read == *bytes => {}
                    Ok(read) => {
                        return failed(
                            format!(
                                "{name} was added with {} byte(s) instead of the {} byte(s) it \
                                 was planned with; nothing was written",
                                read.len(),
                                bytes.len()
                            ),
                            ErrorClass::InternalError,
                        )
                    }
                    Err(message) => {
                        return failed(
                            format!("{name} cannot be read back from the package: {message}"),
                            ErrorClass::InternalError,
                        )
                    }
                }
            }
            if let Err(error) = write_atomically_checked(
                Path::new(&observation.normalized),
                &rebuilt,
                &record.revision,
            ) {
                let (summary, class) = match error {
                    ConditionalWriteError::Conflict { actual, .. } => {
                        let actual = actual
                            .as_deref()
                            .map(|digest| digest[..19.min(digest.len())].to_string())
                            .unwrap_or_else(|| "absent".to_string());
                        (
                            format!(
                                "{} changed while it was being written ({} -> {}); the newer \
                                 version was preserved and nothing was written. Read it again \
                                 before replacing text.",
                                observation.normalized,
                                &record.revision[..19.min(record.revision.len())],
                                actual
                            ),
                            ErrorClass::InvalidInput,
                        )
                    }
                    ConditionalWriteError::Io(error) => {
                        (format!("write failed: {error}"), ErrorClass::ExternalError)
                    }
                };
                return failed(summary, class);
            }
            // Read back from disk and re-parse: the report describes the file
            // that exists, not the bytes that were meant to be written.
            let written = match std::fs::read(&observation.normalized) {
                Ok(bytes) => bytes,
                Err(error) => {
                    return ToolExecution {
                        outcome: Outcome::OutcomeUnknown,
                        summary: format!(
                            "{} was written but cannot be read back: {error}",
                            observation.normalized
                        ),
                        output: None,
                        output_digest: None,
                        exit_code: None,
                        error_class: Some(ErrorClass::ExternalError),
                        truncated: false,
                        execution_quiescent: true,
                        side_effect_started: true,
                        details: None,
                    }
                }
            };
            if written != rebuilt {
                return ToolExecution {
                    outcome: Outcome::OutcomeUnknown,
                    summary: format!(
                        "{} was written but reads back different; another writer may be active",
                        observation.normalized
                    ),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::ExternalError),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: true,
                    details: None,
                };
            }
            let written_part = read_part(&written, DOCUMENT_PART)
                .ok()
                .and_then(|part| String::from_utf8(part).ok());
            let verified = match written_part
                .as_deref()
                .and_then(|xml| parse_document(xml).ok())
            {
                Some(document) => document,
                None => {
                    return ToolExecution {
                        outcome: Outcome::OutcomeUnknown,
                        summary: format!(
                            "{} was written but the package no longer parses; the file may be \
                             damaged",
                            observation.normalized
                        ),
                        output: None,
                        output_digest: None,
                        exit_code: None,
                        error_class: Some(ErrorClass::InternalError),
                        truncated: false,
                        execution_quiescent: true,
                        side_effect_started: true,
                        details: None,
                    }
                }
            };
            let verified_text = verified.text();
            if (!plan.probe.is_empty() && !verified_text.contains(&plan.probe))
                || verified.paragraphs != before.paragraphs + plan.paragraph_delta
                || verified.tables != before.tables
                || (!plan.xml_probe.is_empty()
                    && !written_part
                        .as_deref()
                        .map(|xml| xml.contains(&plan.xml_probe))
                        .unwrap_or(false))
            {
                return ToolExecution {
                    outcome: Outcome::OutcomeUnknown,
                    summary: format!(
                        "{} was written but does not read back as the requested edit",
                        observation.normalized
                    ),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::InternalError),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: true,
                    details: None,
                };
            }
            // The parts the operation added are read back from the file that exists, so
            // "the media part is the image, byte for byte" is a fact about the write and
            // not about the intent.
            for (name, bytes) in &plan.package.added {
                match read_part(&written, name) {
                    Ok(read) if read == *bytes => {}
                    _ => {
                        return ToolExecution {
                            outcome: Outcome::OutcomeUnknown,
                            summary: format!(
                                "{} was written but {name} does not read back as the bytes that \
                                 were added",
                                observation.normalized
                            ),
                            output: None,
                            output_digest: None,
                            exit_code: None,
                            error_class: Some(ErrorClass::InternalError),
                            truncated: false,
                            execution_quiescent: true,
                            side_effect_started: true,
                            details: None,
                        };
                    }
                }
            }
            read_ledger::rebind(&ctx, &observation.normalized, &written);
            let mut report = json!({
                "path": observation.normalized,
                "operation": operation.name(),
                "paragraphIndex": plan.paragraph_index,
                "runsTouched": plan.runs_touched,
                "paragraphsBefore": before.paragraphs,
                "paragraphsAfter": verified.paragraphs,
                "tablesBefore": before.tables,
                "tablesAfter": verified.tables,
                "partsPreserved": preserved,
                "revisionBefore": record.revision,
                "revisionAfter": sha256_digest(&written),
                "replaced": prepared.arguments.get("oldText").cloned().unwrap_or(Value::Null),
                "with": new_text,
                "reflow": reflow_report,
                "details": plan.details,
            });
            if let Some(match_summary) = plan.match_summary {
                report["matchSummary"] = Value::String(match_summary);
            }
            let output = serde_json::to_vec(&report).unwrap_or_default();
            let mut summary = format!(
                "{}; {} other part(s) copied byte for byte; paragraphs {}= {}, tables {}",
                plan.summary, preserved, before.paragraphs, verified.paragraphs, verified.tables
            );
            if let Some(reflow) = &reflow_report {
                summary.push_str(&format!(
                    "; reflow: the replacement re-laid out the field line \"{}\" and took {} of \
                     its alignment whitespace with it, as the call asked",
                    reflow["label"].as_str().unwrap_or_default(),
                    reflow["removedRuns"].as_str().unwrap_or_default()
                ));
            }
            let mut execution = ToolExecution::succeeded(summary, output);
            execution.side_effect_started = true;
            execution.details = Some(json!({(pet_kernel::ports::REWIND_COMMITS_KEY): [
                pet_kernel::ports::RewindCommit { path: observation.normalized.clone(), digest: Some(sha256_digest(&rebuilt)) }
            ]}));
            execution
        })
    }
}

fn plan_operation(
    xml: &str,
    package: &[u8],
    layout: &Layout,
    operation: DocOperation,
    arguments: &Value,
    new_text: &str,
    image: Option<&ImageFile>,
) -> Result<Plan, String> {
    match operation {
        DocOperation::ReplaceText => {
            let old_text = arguments
                .get("oldText")
                .and_then(|value| value.as_str())
                .ok_or_else(|| "oldText must be a string".to_string())?;
            let selector = selector_from(arguments).map_err(|error| error.message)?;
            let plan = plan_replacement(xml, layout, old_text, new_text, selector)?;
            let total = plan.matched_total;
            let mut match_summary = match selector {
                Selector::All if total > 1 => format!("replaced occurrences 1-{total} of {total}"),
                Selector::Nth(number) => format!("replaced occurrence {number} of {total}"),
                Selector::Unique | Selector::All => "replaced occurrence 1 of 1".to_string(),
            };
            let unchanged = total - plan.occurrences;
            match unchanged {
                0 => {}
                1 => match_summary.push_str("; 1 other match left unchanged"),
                _ => match_summary.push_str(&format!("; {unchanged} other matches left unchanged")),
            }
            Ok(Plan {
                edits: plan.edits,
                paragraph_delta: 0,
                probe: new_text.to_string(),
                xml_probe: String::new(),
                paragraph_index: plan.paragraphs.first().copied().unwrap_or_default(),
                runs_touched: plan.spans_touched,
                summary: format!(
                    "{match_summary}; replaced {old_text:?} with {new_text:?}; paragraphs and \
                     tables otherwise untouched"
                ),
                match_summary: Some(match_summary),
                details: json!({"occurrencesReplaced": plan.occurrences}),
                package: PackagePatch::default(),
            })
        }
        DocOperation::InsertParagraphs => {
            let anchor = arguments
                .get("anchorText")
                .and_then(|value| value.as_str())
                .ok_or_else(|| "anchorText must be a string".to_string())?;
            let inherit_style = arguments
                .get("inheritStyle")
                .and_then(|value| value.as_bool())
                .unwrap_or(false);
            let plan = plan_insert_paragraphs(xml, layout, anchor, new_text, inherit_style)?;
            let mut lines: Vec<&str> = new_text.split('\n').collect();
            if lines
                .last()
                .map(|line| line.trim().is_empty())
                .unwrap_or(false)
            {
                lines.pop();
            }
            Ok(Plan {
                edits: plan.edits,
                paragraph_delta: plan.inserted,
                probe: lines.join("\n"),
                xml_probe: String::new(),
                paragraph_index: plan.anchor,
                runs_touched: plan.inserted,
                summary: format!(
                    "inserted {} paragraph(s) after paragraph {}",
                    plan.inserted, plan.anchor
                ),
                match_summary: None,
                details: json!({
                    "paragraphsInserted": plan.inserted,
                    "inheritStyle": inherit_style,
                }),
                package: PackagePatch::default(),
            })
        }
        DocOperation::FillCell => {
            let target = cell_target_from(arguments).map_err(|error| error.message)?;
            let plan = plan_fill_cell(xml, layout, &target, new_text)?;
            Ok(Plan {
                edits: plan.edits,
                paragraph_delta: 0,
                probe: new_text.to_string(),
                xml_probe: String::new(),
                paragraph_index: 0,
                runs_touched: 1,
                summary: format!(
                    "filled table {} row {} column {}",
                    plan.table, plan.row, plan.column
                ),
                match_summary: None,
                details: json!({
                    "table": plan.table,
                    "row": plan.row,
                    "column": plan.column,
                }),
                package: PackagePatch::default(),
            })
        }
        DocOperation::InsertImage => {
            let anchor = arguments
                .get("anchorText")
                .and_then(|value| value.as_str())
                .ok_or_else(|| "anchorText must be a string".to_string())?;
            let image = image.ok_or_else(|| {
                "the image must be loaded before the image is planned".to_string()
            })?;
            plan_insert_image(xml, package, layout, anchor, image, arguments)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{context, normalized, temp_dir};
    use std::collections::BTreeMap;
    use std::io::Read;
    use std::path::{Path, PathBuf};

    fn fixture(name: &str) -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(name)
    }

    fn copy_fixture(name: &str, dir: &Path) -> PathBuf {
        let target = dir.join(name);
        std::fs::copy(fixture(name), &target).expect("fixture copy");
        target
    }

    /// A .docx with one paragraph per entry, written here so a test can decide how
    /// often a phrase repeats without leaning on a fixture's layout.
    fn write_paragraph_docx(path: &Path, paragraphs: &[&str]) {
        use std::io::Write;
        let file = std::fs::File::create(path).expect("create docx");
        let mut writer = zip::ZipWriter::new(file);
        let options = zip::write::SimpleFileOptions::default();
        writer
            .start_file("[Content_Types].xml", options)
            .expect("start content types");
        writer.write_all(b"<Types/>").expect("write content types");
        let mut body = String::new();
        for text in paragraphs {
            body.push_str(&format!("<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"));
        }
        let document = format!(
            "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
             <w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">\
             <w:body>{body}</w:body></w:document>"
        );
        writer
            .start_file("word/document.xml", options)
            .expect("start document");
        writer
            .write_all(document.as_bytes())
            .expect("write document");
        writer.finish().expect("finish docx");
    }

    fn run_read(path: &Path, ctx: &ToolContext) -> ToolExecution {
        let prepared = DocRead::default()
            .prepare(&json!({"path": normalized(path)}), ctx)
            .expect("prepare doc.read");
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(DocRead::default().execute(&prepared, ctx.clone(), CancelToken::new()))
    }

    fn run_replace(
        path: &Path,
        old: &str,
        new: &str,
        ctx: &ToolContext,
    ) -> Result<ToolExecution, pet_kernel::ports::ToolError> {
        let prepared = DocReplace.prepare(
            &json!({"path": normalized(path), "oldText": old, "newText": new}),
            ctx,
        )?;
        Ok(tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(DocReplace.execute(&prepared, ctx.clone(), CancelToken::new())))
    }

    fn read_json(execution: &ToolExecution) -> Value {
        serde_json::from_slice(execution.output.as_deref().unwrap_or(b"{}"))
            .unwrap_or_else(|_| json!({}))
    }

    fn run_read_with(
        path: &Path,
        extra: Value,
        ctx: &ToolContext,
    ) -> Result<ToolExecution, pet_kernel::ports::ToolError> {
        let mut arguments = json!({"path": normalized(path)});
        if let (Some(target), Some(source)) = (arguments.as_object_mut(), extra.as_object()) {
            for (key, value) in source {
                target.insert(key.clone(), value.clone());
            }
        }
        let prepared = DocRead::default().prepare(&arguments, ctx)?;
        Ok(tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(DocRead::default().execute(&prepared, ctx.clone(), CancelToken::new())))
    }

    /// Every zip entry with its decompressed bytes, CRC and compressed size. The
    /// compressed size is what proves the untouched parts were copied rather
    /// than re-compressed.
    fn zip_entries(path: &Path) -> BTreeMap<String, (Vec<u8>, u32, u64)> {
        let bytes = std::fs::read(path).expect("zip bytes");
        let mut archive = zip::ZipArchive::new(std::io::Cursor::new(bytes)).expect("zip");
        let mut entries = BTreeMap::new();
        for index in 0..archive.len() {
            let mut entry = archive.by_index(index).expect("entry");
            let name = entry.name().expect("entry name").to_string();
            let crc = entry.crc32();
            let compressed = entry.compressed_size();
            let mut content = Vec::new();
            entry.read_to_end(&mut content).expect("entry bytes");
            entries.insert(name, (content, crc, compressed));
        }
        entries
    }

    #[test]
    fn doc_read_reports_the_paragraphs_and_tables_of_a_docx() {
        let dir = temp_dir("docread-docx");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["format"], "docx");
        assert_eq!(report["structured"], true);
        assert_eq!(
            report["paragraphs"], 5,
            "kept paragraph boundaries: {report}"
        );
        assert_eq!(report["tables"], 1, "{report}");
        let text = report["text"].as_str().expect("text");
        assert!(text.contains("实验报告"), "{text:?}");
        // The table is rendered as rows of cells, in document order.
        assert!(text.contains("| 样品 | 温度/℃ | 结论 |"), "{text:?}");
        assert!(text.contains("| B | 150 | 复核 |"), "{text:?}");
        // The cross-run split phrase is one sentence to a reader; the reader must
        // join the runs, or the model sees a document nobody wrote.
        assert!(
            text.contains("本次实验围绕材料性能展开，关键结论如下：样品在恒温条件下表现稳定。"),
            "runs must be joined: {text:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_read_reports_the_source_format_for_text_files() {
        let dir = temp_dir("docread-text");
        let path = dir.join("notes.md");
        std::fs::write(&path, "# Title\n\nbody\n").expect("write");
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["format"], "md");
        assert_eq!(report["structured"], false);
        assert_eq!(report["text"], "# Title\n\nbody\n");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_read_refuses_a_format_it_cannot_read() {
        let dir = temp_dir("docread-unknown");
        let path = dir.join("table.xlsx");
        std::fs::write(&path, b"not really xlsx").expect("write");
        let ctx = context(&dir, "operation:docread");
        let error = DocRead::default()
            .prepare(&json!({"path": normalized(&path)}), &ctx)
            .expect_err("an unsupported format must be refused, not guessed");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains(".docx"), "got {:?}", error.message);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_read_refuses_a_file_that_does_not_exist() {
        let dir = temp_dir("docread-absent");
        let ctx = context(&dir, "operation:docread");
        let error = DocRead::default()
            .prepare(&json!({"path": normalized(&dir.join("nope.docx"))}), &ctx)
            .expect_err("a missing file is not a document");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A long document is read in pages, and the pages are the document: joining them
    /// byte for byte reproduces the whole text. `MAX_TOOL_TEXT_CHARS` in the context
    /// layer clamps one tool text, so a single read of a 23 000-character report used
    /// to arrive cut off — the model then refused to edit a document whose tail it had
    /// never seen (`evidence/45/e2e-doc-report.md` §3.1).
    #[test]
    fn doc_read_pages_a_long_document_and_the_pages_join_to_the_whole_text() {
        let dir = temp_dir("docread-paging");
        let path = dir.join("notes.md");
        let body: String = (0..400)
            .map(|index| format!("第{index}段：这一行用来把文档撑长，好让它必须分几次才读得完。\n"))
            .collect();
        std::fs::write(&path, &body).expect("write");
        let ctx = context(&dir, "operation:docread");
        let whole = run_read(&path, &ctx);
        let whole_report = read_json(&whole);
        let whole_text = whole_report["text"].as_str().expect("text").to_string();
        assert_eq!(whole_report["hasMore"], false, "{whole_report}");

        let mut collected = String::new();
        let mut start = 0u64;
        let mut pages = 0usize;
        loop {
            let execution =
                run_read_with(&path, json!({"startChar": start, "maxChars": 512}), &ctx)
                    .expect("prepare paged read");
            assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
            let report = read_json(&execution);
            assert_eq!(report["startChar"], start, "{report}");
            assert_eq!(
                report["totalChars"],
                whole_text.chars().count(),
                "every page must report the document's length, not the page's: {report}"
            );
            let page = report["text"].as_str().expect("text").to_string();
            assert!(
                page.chars().count() <= 512,
                "a page must not exceed maxChars: {}",
                page.chars().count()
            );
            collected.push_str(&page);
            pages += 1;
            if report["hasMore"] == false {
                assert_eq!(report["nextStartChar"], Value::Null, "{report}");
                break;
            }
            start = report["nextStartChar"].as_u64().expect("nextStartChar");
            assert!(pages < 100, "paging must terminate");
        }
        assert!(pages > 1, "the fixture must need more than one page");
        assert_eq!(collected, whole_text, "the pages must be the document");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Omitting the paging arguments keeps today's behaviour: one page from the start,
    /// the same `chars`/`truncated` fields, and the whole text for anything that fits.
    #[test]
    fn doc_read_without_paging_arguments_returns_the_whole_text_as_before() {
        let dir = temp_dir("docread-nopaging");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docread");
        let report = read_json(&run_read(&path, &ctx));
        assert_eq!(report["startChar"], 0, "{report}");
        assert_eq!(report["hasMore"], false, "{report}");
        assert_eq!(report["nextStartChar"], Value::Null, "{report}");
        assert_eq!(report["truncated"], false, "{report}");
        let text = report["text"].as_str().expect("text");
        assert_eq!(report["chars"], text.chars().count(), "{report}");
        assert_eq!(
            report["totalChars"],
            text.chars().count(),
            "an unpaged read of a document that fits reports its length"
        );
        assert!(text.contains("待补完的实验数据"), "{text}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A page size that is not a page: zero is refused before dispatch, and an offset
    /// past the end says how long the document is instead of returning empty pages
    /// forever.
    #[test]
    fn doc_read_refuses_impossible_paging_arguments() {
        let dir = temp_dir("docread-badpaging");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docread");
        let error = run_read_with(&path, json!({"maxChars": 0}), &ctx)
            .expect_err("a zero-sized page must be refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains("maxChars"), "{}", error.message);

        let execution = run_read_with(&path, json!({"startChar": 9_000_000}), &ctx)
            .expect("prepare accepts an integer offset");
        assert_eq!(execution.outcome, Outcome::Failed, "{execution:?}");
        assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
        assert!(
            execution.summary.contains("characters"),
            "the failure must say how long the document is: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_read_refuses_a_document_outside_the_workspace() {
        let workspace = temp_dir("docread-fence-ws");
        let outside = temp_dir("docread-fence-outside");
        let path = copy_fixture("report.docx", &outside);
        let ctx = context(&workspace, "operation:docread");
        let error = DocRead::default()
            .prepare(&json!({"path": normalized(&path)}), &ctx)
            .expect_err("a document outside the workspace must be refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("outside the workspace"),
            "{}",
            error.message
        );
        // And the same document inside the workspace reads normally.
        let inside = copy_fixture("report.docx", &workspace);
        let execution = run_read(&inside, &ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&workspace);
        let _ = std::fs::remove_dir_all(&outside);
    }

    #[test]
    fn doc_read_reports_a_broken_docx_instead_of_guessing() {
        let dir = temp_dir("docread-broken");
        let path = dir.join("broken.docx");
        std::fs::write(&path, b"definitely not a zip").expect("write");
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("zip") || execution.summary.contains("package"),
            "got {:?}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_read_reports_a_docx_that_has_no_document_part() {
        let dir = temp_dir("docread-nopart");
        let path = dir.join("partial.docx");
        {
            let file = std::fs::File::create(&path).expect("create");
            let mut writer = zip::ZipWriter::new(file);
            writer
                .start_file(
                    "[Content_Types].xml",
                    zip::write::SimpleFileOptions::default(),
                )
                .expect("start");
            use std::io::Write;
            writer.write_all(b"<Types/>").expect("write");
            writer.finish().expect("finish");
        }
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("word/document.xml"),
            "the missing part must be named: {:?}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A package whose part declares more than the per-part ceiling is refused before it is
    /// decompressed: `read_to_end` on a 34 MiB `word/document.xml` spends the memory the
    /// entry's header asked for, and the output budget says nothing about that cost.
    #[test]
    fn doc_read_refuses_a_part_that_expands_past_the_limit() {
        let dir = temp_dir("docread-bomb");
        let path = dir.join("bomb.docx");
        {
            use std::io::Write;
            let file = std::fs::File::create(&path).expect("create");
            let mut writer = zip::ZipWriter::new(file);
            let options = zip::write::SimpleFileOptions::default();
            writer
                .start_file("[Content_Types].xml", options)
                .expect("start");
            writer.write_all(b"<Types/>").expect("write");
            writer
                .start_file("word/document.xml", options)
                .expect("start");
            writer
                .write_all(
                    b"<?xml version='1.0'?><w:document \
                      xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">\
                      <w:body>",
                )
                .expect("head");
            let unit = b"<w:p><w:r><w:t>x</w:t></w:r></w:p>";
            let chunk: Vec<u8> = unit.repeat(4096);
            let mut written = 0u64;
            while written < DOCX_PART_LIMIT_BYTES + 2 * 1024 * 1024 {
                writer.write_all(&chunk).expect("body");
                written += chunk.len() as u64;
            }
            writer.write_all(b"</w:body></w:document>").expect("tail");
            writer.finish().expect("finish");
        }
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(execution.outcome, Outcome::Failed, "{execution:?}");
        assert!(
            execution
                .summary
                .contains(&DOCX_PART_LIMIT_BYTES.to_string()),
            "the refusal must state the per-part ceiling: {}",
            execution.summary
        );
        assert!(
            execution.summary.contains("word/document.xml"),
            "the refusal must name the part: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The output budget bounds the answer; a file past the parse input ceiling is refused
    /// before a parser is handed it, because the parsers here cannot be stopped once
    /// started.
    #[cfg(windows)]
    #[test]
    fn doc_read_refuses_an_input_larger_than_the_parse_ceiling() {
        let dir = temp_dir("docread-toobig");
        let path = dir.join("big.pdf");
        {
            let file = std::fs::File::create(&path).expect("create");
            file.set_len(DOC_INPUT_LIMIT_BYTES + 1).expect("extend");
        }
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(execution.outcome, Outcome::Failed, "{execution:?}");
        assert_eq!(
            execution.error_class,
            Some(ErrorClass::ResourceExhausted),
            "an input past the ceiling is a resource limit, not a broken file: {}",
            execution.summary
        );
        assert!(
            execution
                .summary
                .contains(&DOC_INPUT_LIMIT_BYTES.to_string()),
            "the refusal must state the ceiling: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A page whose content is drawn, not written: a PDF with a rectangle and no text
    /// operator is what a scan looks like to an extractor. The read used to return `text: ""`
    /// inside a *successful* paged result, which reads as "this document says nothing".
    #[test]
    fn doc_read_reports_a_pdf_without_a_text_layer_as_such() {
        let dir = temp_dir("docread-scanned");
        let path = dir.join("scanned.pdf");
        std::fs::write(&path, drawn_page_pdf()).expect("pdf");
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        let report = read_json(&execution);
        assert_eq!(
            report["textEmpty"],
            json!(true),
            "the answer must say the text layer is empty: {report}"
        );
        assert_eq!(
            report["ocr"]["available"],
            json!(false),
            "the answer must say OCR is not available: {report}"
        );
        assert!(
            report["ocr"]["reason"]
                .as_str()
                .unwrap_or_default()
                .contains("OCR"),
            "the reason has to name what is missing: {report}"
        );
        assert_eq!(
            execution.outcome,
            Outcome::Failed,
            "an extraction that found nothing is not a successful read: {execution:?}"
        );
        assert!(
            execution.summary.contains("text layer") && execution.summary.contains("OCR"),
            "the summary must say what was missing: {}",
            execution.summary
        );
        assert_eq!(report["text"], json!(""), "{report}");
        assert_eq!(report["hasMore"], json!(false), "{report}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A minimal, valid PDF whose single page draws a filled rectangle and writes no text.
    fn drawn_page_pdf() -> Vec<u8> {
        let content = "0 0 200 200 re f\n";
        let objects = [
            "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string(),
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R \
             /Resources << >> >>"
                .to_string(),
            format!(
                "<< /Length {} >>\nstream\n{content}endstream",
                content.len()
            ),
        ];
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

    #[test]
    fn doc_read_extracts_text_from_a_pdf() {
        let dir = temp_dir("docread-pdf");
        let path = copy_fixture("sample.pdf", &dir);
        let ctx = context(&dir, "operation:docread");
        let execution = run_read(&path, &ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["format"], "pdf");
        assert_eq!(report["structured"], false);
        let text = report["text"].as_str().expect("text");
        assert!(text.contains("Hello PDF text"), "got {text:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_replaces_across_runs_and_leaves_every_other_part_alone() {
        let dir = temp_dir("docreplace-cross-run");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = zip_entries(&path);
        let execution =
            run_replace(&path, "待补完的实验数据", "已完成的三组数据", &ctx).expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["paragraphsAfter"], report["paragraphsBefore"]);
        assert_eq!(report["tablesAfter"], report["tablesBefore"]);

        // Read through the reader again: the old phrase is gone, the new one is a
        // single sentence, and the structure survived.
        let read_back = run_read(&path, &ctx);
        let text = read_json(&read_back)["text"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(text.contains("已完成的三组数据见下表。"), "{text:?}");
        assert!(!text.contains("待补完的实验数据"), "{text:?}");
        assert_eq!(read_json(&read_back)["tables"], 1, "the table survived");

        let after = zip_entries(&path);
        assert_eq!(before.len(), after.len(), "no part may be lost");
        for (name, (bytes, crc, compressed)) in &before {
            if name == "word/document.xml" {
                continue;
            }
            let (after_bytes, after_crc, after_compressed) = after
                .get(name)
                .unwrap_or_else(|| panic!("{name} went missing"));
            assert_eq!(bytes, after_bytes, "{name} content changed");
            assert_eq!(crc, after_crc, "{name} crc changed");
            assert_eq!(
                compressed, after_compressed,
                "{name} was re-compressed instead of copied"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_keeps_the_first_runs_formatting_and_leaves_other_runs_alone() {
        let dir = temp_dir("docreplace-format");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = zip_entries(&path);
        let before_xml = String::from_utf8(before["word/document.xml"].0.clone()).expect("xml");
        // The phrase starts in an unformatted run and continues into the bold one.
        let execution =
            run_replace(&path, "展开，关键结论如下", "展开，核心结论如下", &ctx).expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let after = zip_entries(&path);
        let after_xml = String::from_utf8(after["word/document.xml"].0.clone()).expect("xml");
        // Formatting properties are not thrown away by the text move.
        assert_eq!(
            before_xml.matches("<w:b/>").count(),
            after_xml.matches("<w:b/>").count(),
            "run formatting dropped"
        );
        assert!(after_xml.contains("核心结论"), "replacement missing");
        // The merged text lives in the first run of the paragraph, which is the
        // run that did not carry the bold property.
        let paragraph_at = after_xml.find("展开，核心结论如下").expect("text");
        let bold_before = after_xml[..paragraph_at].matches("<w:b/>").count();
        let all_bold = after_xml.matches("<w:b/>").count();
        assert!(
            bold_before < all_bold,
            "the merged text must keep the first run's formatting, not the bold one"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_a_file_that_was_not_read() {
        let dir = temp_dir("docreplace-unread");
        let path = copy_fixture("report.docx", &dir);
        let before = std::fs::read(&path).expect("bytes");
        let ctx = context(&dir, "operation:docreplace");
        let error = DocReplace
            .prepare(
                &json!({
                    "path": normalized(&path),
                    "oldText": "待补完的实验数据",
                    "newText": "x"
                }),
                &ctx,
            )
            .expect_err("doc.replace needs a prior doc.read");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("doc.read"),
            "got {:?}",
            error.message
        );
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_text_that_occurs_more_than_once() {
        let dir = temp_dir("docreplace-ambiguous");
        let path = copy_fixture("duplicate.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        let execution = run_replace(&path, "重复出现的文本", "x", &ctx).expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains('2'),
            "the count must be reported: {:?}",
            execution.summary
        );
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_a_file_that_changed_after_it_was_read() {
        let dir = temp_dir("docreplace-stale");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        // Another writer replaces the whole package between read and write.
        std::fs::copy(fixture("duplicate.docx"), &path).expect("external write");
        let before = std::fs::read(&path).expect("bytes");
        let execution = run_replace(&path, "待补完的实验数据", "x", &ctx).expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("changed") || execution.summary.contains("revision"),
            "got {:?}",
            execution.summary
        );
        assert_eq!(
            std::fs::read(&path).expect("bytes"),
            before,
            "the other writer's package must survive"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A docx rewrite derived from the approved package must not overwrite a third-party
    /// package saved in the before-publish window: the shared conditional publisher re-checks
    /// the approved revision after staging and preserves the newer version on conflict.
    #[test]
    fn doc_replace_conflict_in_the_before_publish_window_preserves_the_third_party_package() {
        let dir = temp_dir("docreplace-publish-race");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docreplace-race");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let prepared = DocReplace
            .prepare(
                &json!({
                    "path": normalized(&path),
                    "oldText": "待补完的实验数据",
                    "newText": "已完成的三组数据"
                }),
                &ctx,
            )
            .expect("prepare doc.replace");
        let third_party = std::fs::read(fixture("duplicate.docx")).expect("third-party docx");
        assert_ne!(
            third_party,
            std::fs::read(&path).expect("original package"),
            "the third-party package has to differ from the read one"
        );

        let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
        let thread_path = path.clone();
        let thread_ctx = ctx.clone();
        let worker = std::thread::spawn(move || {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .expect("runtime");
            runtime.block_on(DocReplace.execute(&prepared, thread_ctx, CancelToken::new()))
        });
        let hit = seam.wait_hit(std::time::Duration::from_secs(10));
        if !hit {
            seam.release();
        }
        assert!(hit, "doc.replace reached the before-publish window");
        std::fs::write(&thread_path, &third_party).expect("third-party package save");
        seam.release();
        let execution = worker.join().expect("doc.replace thread");

        assert_eq!(
            execution.outcome,
            Outcome::Failed,
            "a changed package revision must be refused: {}",
            execution.summary
        );
        assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
        assert!(
            execution.summary.contains("changed")
                || execution.summary.contains("conflict")
                || execution.summary.contains("revision")
                || execution.summary.contains("preserved"),
            "the answer must state the conflict: {:?}",
            execution.summary
        );
        assert!(!execution.side_effect_started, "{execution:?}");
        assert_eq!(
            std::fs::read(&path).expect("package on disk"),
            third_party,
            "the third-party package must survive byte for byte"
        );
        let staging: Vec<String> = std::fs::read_dir(&dir)
            .expect("dir")
            .flatten()
            .map(|entry| entry.file_name().to_string_lossy().into_owned())
            .filter(|name| {
                name.starts_with(&format!(".{}", "report.docx")) && name.contains(".tmp-")
            })
            .collect();
        assert!(
            staging.is_empty(),
            "a refused conditional publish leaves no staging file: {staging:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_text_that_is_not_there_and_writes_nothing() {
        let dir = temp_dir("docreplace-missing");
        let path = copy_fixture("report.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        let execution = run_replace(&path, "根本没有这句话", "x", &ctx).expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains('0'),
            "got {:?}",
            execution.summary
        );
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        assert!(!execution.side_effect_started);
        let leftovers: Vec<String> = std::fs::read_dir(&dir)
            .expect("dir")
            .flatten()
            .map(|entry| entry.file_name().to_string_lossy().to_string())
            .filter(|name| name != "report.docx")
            .collect();
        assert!(
            leftovers.is_empty(),
            "temp files left behind: {leftovers:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_a_file_that_is_not_a_docx() {
        let dir = temp_dir("docreplace-not-docx");
        let path = dir.join("note.txt");
        std::fs::write(&path, "plain text").expect("write");
        let ctx = context(&dir, "operation:docreplace");
        let error = DocReplace
            .prepare(
                &json!({"path": normalized(&path), "oldText": "plain", "newText": "x"}),
                &ctx,
            )
            .expect_err("doc.replace only touches .docx packages");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains(".docx"), "got {:?}", error.message);
        let _ = std::fs::remove_dir_all(&dir);
    }

    fn run_edit(
        path: &Path,
        mut arguments: Value,
        ctx: &ToolContext,
    ) -> Result<ToolExecution, pet_kernel::ports::ToolError> {
        if let Some(object) = arguments.as_object_mut() {
            object.insert("path".to_string(), json!(normalized(path)));
        }
        let prepared = DocReplace.prepare(&arguments, ctx)?;
        Ok(tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(DocReplace.execute(&prepared, ctx.clone(), CancelToken::new())))
    }

    fn document_xml(path: &Path) -> String {
        String::from_utf8(zip_entries(path)["word/document.xml"].0.clone())
            .expect("document.xml is utf-8")
    }

    fn text_of(path: &Path, ctx: &ToolContext) -> String {
        let execution = run_read(path, ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        read_json(&execution)["text"]
            .as_str()
            .unwrap_or_default()
            .to_string()
    }

    /// How many whitespace characters a text holds: the alignment a field line is made
    /// of, counted the way the guard counts it.
    fn whitespace_chars(text: &str) -> usize {
        text.chars()
            .filter(|character| character.is_whitespace())
            .count()
    }

    /// The longest common prefix and suffix of `before` and `after`.
    fn shared_edges(before: &str, after: &str) -> (usize, usize) {
        let before_bytes = before.as_bytes();
        let after_bytes = after.as_bytes();
        let mut prefix = 0usize;
        while prefix < before_bytes.len()
            && prefix < after_bytes.len()
            && before_bytes[prefix] == after_bytes[prefix]
        {
            prefix += 1;
        }
        while !before.is_char_boundary(prefix) {
            prefix -= 1;
        }
        let mut suffix = 0usize;
        while suffix < before_bytes.len() - prefix
            && suffix < after_bytes.len() - prefix
            && before_bytes[before_bytes.len() - 1 - suffix]
                == after_bytes[after_bytes.len() - 1 - suffix]
        {
            suffix += 1;
        }
        while !before.is_char_boundary(before_bytes.len() - suffix) {
            suffix -= 1;
        }
        (prefix, suffix)
    }

    /// Everything except `word/document.xml` must be the same bytes, compressed the
    /// same way — the guarantee the whole module exists for.
    fn assert_other_parts_preserved(
        before: &BTreeMap<String, (Vec<u8>, u32, u64)>,
        after: &BTreeMap<String, (Vec<u8>, u32, u64)>,
    ) {
        assert_eq!(before.len(), after.len(), "no part may be lost");
        for (name, (bytes, crc, compressed)) in before {
            if name == "word/document.xml" {
                continue;
            }
            let (after_bytes, after_crc, after_compressed) = after
                .get(name)
                .unwrap_or_else(|| panic!("{name} went missing"));
            assert_eq!(bytes, after_bytes, "{name} content changed");
            assert_eq!(crc, after_crc, "{name} crc changed");
            assert_eq!(
                compressed, after_compressed,
                "{name} was re-compressed instead of copied"
            );
        }
    }

    /// The same guarantee as [`assert_other_parts_preserved`], stated for an operation
    /// that is allowed to change a named set of parts and to add new ones: everything
    /// outside `changed` keeps its bytes, its crc and its compressed size, and nothing
    /// appears that was not named.
    fn assert_package_delta(
        before: &BTreeMap<String, (Vec<u8>, u32, u64)>,
        after: &BTreeMap<String, (Vec<u8>, u32, u64)>,
        changed: &[&str],
        added: &[&str],
    ) {
        for name in changed {
            assert!(
                after.contains_key(*name),
                "{name} was supposed to be rewritten and is not in the package"
            );
        }
        for name in added {
            assert!(
                !before.contains_key(*name),
                "{name} was supposed to be new and was already there"
            );
            assert!(after.contains_key(*name), "{name} was not added");
        }
        assert_eq!(
            after.len(),
            before.len() + added.len(),
            "the package gained {:?} and lost {:?}",
            after
                .keys()
                .filter(|name| !before.contains_key(*name))
                .collect::<Vec<_>>(),
            before
                .keys()
                .filter(|name| !after.contains_key(*name))
                .collect::<Vec<_>>(),
        );
        for (name, (bytes, crc, compressed)) in before {
            if changed.contains(&name.as_str()) {
                continue;
            }
            let (after_bytes, after_crc, after_compressed) = after
                .get(name)
                .unwrap_or_else(|| panic!("{name} went missing"));
            assert_eq!(bytes, after_bytes, "{name} content changed");
            assert_eq!(crc, after_crc, "{name} crc changed");
            assert_eq!(
                compressed, after_compressed,
                "{name} was re-compressed instead of copied"
            );
        }
    }

    fn image_fixture(name: &str) -> Vec<u8> {
        std::fs::read(fixture(name)).unwrap_or_else(|error| panic!("{name}: {error}"))
    }

    /// A call that must be refused with `needle` somewhere in the message, and must
    /// leave the document exactly as it was. Both refusal shapes count: `prepare`
    /// rejects the call before it runs (an `Err`), and `execute` refuses it later
    /// (a `Failed` execution); either way not one byte may be written.
    fn assert_refused_without_writing(
        path: &Path,
        arguments: Value,
        ctx: &ToolContext,
        needle: &str,
    ) {
        let before = std::fs::read(path).expect("bytes before");
        let message = match run_edit(path, arguments, ctx) {
            Err(error) => error.message,
            Ok(execution) => {
                assert_eq!(
                    execution.outcome,
                    Outcome::Failed,
                    "the call has to be refused: {}",
                    execution.summary
                );
                execution.summary
            }
        };
        assert!(
            message.contains(needle),
            "the refusal must say {needle:?}: {message}"
        );
        assert_eq!(
            std::fs::read(path).expect("bytes after"),
            before,
            "a refused call must not write anything"
        );
    }

    /// The interpreter that carries python-docx, when this machine has one.
    ///
    /// `None` is honest: the independent read did not run, and the test says so instead
    /// of passing on a check it never made. `PET_PYTHON` overrides the search for a
    /// machine whose interpreter lives somewhere else.
    fn python_with_docx() -> Option<PathBuf> {
        let mut candidates: Vec<PathBuf> = Vec::new();
        if let Some(explicit) = std::env::var_os("PET_PYTHON") {
            candidates.push(PathBuf::from(explicit));
        }
        candidates.push(PathBuf::from(
            "D:/dsh-pet-4.5/evidence/45/r0-runtime/venv/Scripts/python.exe",
        ));
        candidates.push(PathBuf::from("python3"));
        candidates.push(PathBuf::from("python"));
        for candidate in candidates {
            let found = std::process::Command::new(&candidate)
                .args(["-c", "import docx"])
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .map(|status| status.success())
                .unwrap_or(false);
            if found {
                return Some(candidate);
            }
        }
        None
    }

    /// Reads a package with python-docx and returns what it saw, or panics with the
    /// reader's own complaint.
    fn independent_image_report(python: &Path, path: &Path) -> Value {
        let script = fixture("check_docx_image.py");
        let output = std::process::Command::new(python)
            .arg(&script)
            .arg(path)
            .output()
            .expect("run the independent reader");
        let stdout = String::from_utf8_lossy(&output.stdout).to_string();
        let stderr = String::from_utf8_lossy(&output.stderr).to_string();
        assert!(
            output.status.success(),
            "the independent reader refused the package: {stderr}{stdout}"
        );
        serde_json::from_str(&stdout)
            .unwrap_or_else(|error| panic!("the reader's report did not parse: {error}\n{stdout}"))
    }

    // -- P0-c1: write where nothing exists yet ----------------------------------
    //
    // "补正文" is not a string replacement: the position holds no text to match, and
    // the paragraph does not exist yet. Inserting after an anchor is the operation the
    // end-to-end run had no way to express, which is why the model's only move was to
    // append its probe strings behind a heading.

    #[test]
    fn doc_replace_inserts_paragraphs_after_an_anchor_and_keeps_its_formatting() {
        let dir = temp_dir("docinsert-format");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docinsert");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before_entries = zip_entries(&path);
        let before_xml = document_xml(&path);

        let execution = run_edit(
            &path,
            json!({
                "operation": "insertParagraphs",
                "anchorText": "居中说明：",
                "newText": "第一行正文\n第二行正文"
            }),
            &ctx,
        )
        .expect("prepare the insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["paragraphsAfter"].as_u64(),
            report["paragraphsBefore"].as_u64().map(|count| count + 2),
            "two paragraphs were inserted: {report}"
        );
        assert_eq!(report["tablesAfter"], report["tablesBefore"], "{report}");
        assert_eq!(report["operation"], "insertParagraphs", "{report}");

        // The document reads as the report would write it: the new paragraphs sit
        // directly under the anchor, in order.
        let after_text = text_of(&path, &ctx);
        assert!(
            after_text.contains("居中说明：\n第一行正文\n第二行正文\n重复标记"),
            "{after_text:?}"
        );

        // The inserted paragraph keeps the anchor's paragraph formatting — alignment
        // in this fixture — so it looks like a paragraph of this document and not
        // like a bare run dropped between two others.
        let after_xml = document_xml(&path);
        let inserted_at = after_xml.find("第一行正文").expect("inserted text");
        let paragraph_start = after_xml[..inserted_at]
            .rfind("<w:p>")
            .or_else(|| after_xml[..inserted_at].rfind("<w:p "))
            .expect("the inserted paragraph opens somewhere");
        let inserted_paragraph = &after_xml[paragraph_start..inserted_at];
        assert!(
            inserted_paragraph.contains("<w:jc w:val=\"center\"/>"),
            "the inserted paragraph lost the anchor's w:pPr: {inserted_paragraph:?}"
        );

        // Nothing else moved: document.xml is the old one plus one contiguous
        // insertion, so every untouched paragraph keeps its runs and its w:rPr
        // byte for byte.
        let (prefix, suffix) = shared_edges(&before_xml, &after_xml);
        assert_eq!(
            prefix + suffix,
            before_xml.len(),
            "only an insertion may change document.xml"
        );
        assert!(after_xml.len() > before_xml.len());
        assert_other_parts_preserved(&before_entries, &zip_entries(&path));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `inheritStyle` is the escape hatch for the one case the default gets wrong on
    /// purpose: a caller that wants the inserted paragraph to be a copy of the anchor
    /// asks for it.
    #[test]
    fn doc_replace_can_copy_the_anchor_style_when_the_caller_asks_for_it() {
        let dir = temp_dir("docinsert-inherit");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docinsert");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({
                "operation": "insertParagraphs",
                "anchorText": "实验报告模板",
                "newText": "副标题",
                "inheritStyle": true
            }),
            &ctx,
        )
        .expect("prepare the insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let after_xml = document_xml(&path);
        let inserted_at = after_xml.find("副标题").expect("inserted text");
        let paragraph_start = after_xml[..inserted_at]
            .rfind("<w:p>")
            .expect("the inserted paragraph");
        let inserted_paragraph = &after_xml[paragraph_start..inserted_at];
        assert!(
            inserted_paragraph.contains("<w:pStyle w:val=\"Heading1\"/>"),
            "inheritStyle must copy the heading style: {inserted_paragraph:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The default is the body-paragraph case: inserting under a heading must not
    /// produce a second heading, so the style and the numbering are dropped while the
    /// layout properties are kept.
    #[test]
    fn doc_replace_does_not_turn_inserted_body_text_into_a_heading() {
        let dir = temp_dir("docinsert-body");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docinsert");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({
                "operation": "insertParagraphs",
                "anchorText": "实验报告模板",
                "newText": "本段属于正文。"
            }),
            &ctx,
        )
        .expect("prepare the insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let after_xml = document_xml(&path);
        let inserted_at = after_xml.find("本段属于正文").expect("inserted text");
        let paragraph_start = after_xml[..inserted_at]
            .rfind("<w:p>")
            .expect("the inserted paragraph");
        let inserted_paragraph = &after_xml[paragraph_start..inserted_at];
        assert!(
            !inserted_paragraph.contains("Heading1"),
            "body text must not inherit the heading style: {inserted_paragraph:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_an_anchor_that_is_not_a_paragraph() {
        let dir = temp_dir("docinsert-anchor");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docinsert");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        let execution = run_edit(
            &path,
            json!({
                "operation": "insertParagraphs",
                "anchorText": "这一段根本不存在",
                "newText": "正文"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("no paragraph"),
            "{}",
            execution.summary
        );
        assert!(!execution.side_effect_started);
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- P0-c2: write into an empty cell ----------------------------------------
    //
    // A blank template's open positions are *empty cells*: there is no text to match,
    // so the string-replacement tool could only reach them by appending to the label in
    // the neighbouring cell. Addressing the cell itself is what the shape asks for.

    #[test]
    fn doc_replace_fills_an_empty_cell_by_coordinates() {
        let dir = temp_dir("docfill-coords");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before_entries = zip_entries(&path);

        let execution = run_edit(
            &path,
            json!({
                "operation": "fillCell",
                "table": 0,
                "row": 0,
                "column": 1,
                "newText": "张三"
            }),
            &ctx,
        )
        .expect("prepare the fill");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["details"]["table"], 0, "{report}");
        assert_eq!(report["details"]["row"], 0, "{report}");
        assert_eq!(report["details"]["column"], 1, "{report}");
        assert_eq!(
            report["paragraphsAfter"], report["paragraphsBefore"],
            "a cell paragraph already existed, so the paragraph count is unchanged"
        );

        let after_text = text_of(&path, &ctx);
        assert!(
            after_text.contains("| 学生姓名： | 张三 | 学号： |  |"),
            "the cell must hold the value and its neighbours must not move: {after_text:?}"
        );
        assert_other_parts_preserved(&before_entries, &zip_entries(&path));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_fills_the_cell_beside_a_label() {
        let dir = temp_dir("docfill-label");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        for (label, value) in [
            ("学生姓名：", "张三"),
            ("学号：", "00000000"),
            ("实验地点：", "教三-201"),
        ] {
            let execution = run_edit(
                &path,
                json!({"operation": "fillCell", "label": label, "newText": value}),
                &ctx,
            )
            .expect("prepare the fill");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "{label}: {}",
                execution.summary
            );
        }
        let after_text = text_of(&path, &ctx);
        assert!(
            after_text.contains("| 学生姓名： | 张三 | 学号： | 00000000 |"),
            "{after_text:?}"
        );
        assert!(
            after_text.contains("| 实验地点： | 教三-201 | 实验时间： |  |"),
            "{after_text:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `labelOffset: 0` is the other real shape: the label and the value share a cell,
    /// so the value is appended after the label instead of beside it.
    #[test]
    fn doc_replace_appends_to_the_label_cell_when_the_offset_is_zero() {
        let dir = temp_dir("docfill-offset0");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({
                "operation": "fillCell",
                "label": "补充：",
                "labelOffset": 0,
                "newText": "无"
            }),
            &ctx,
        )
        .expect("prepare the fill");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let after_text = text_of(&path, &ctx);
        assert!(after_text.contains("| 补充：无 |  |"), "{after_text:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_refuses_to_overwrite_a_cell_that_already_holds_text() {
        let dir = temp_dir("docfill-occupied");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        // Table 0 row 0 column 0 holds "学生姓名：": filling is for empty cells, and
        // silently replacing text would be a different, unapproved edit.
        let execution = run_edit(
            &path,
            json!({
                "operation": "fillCell",
                "table": 0,
                "row": 0,
                "column": 0,
                "newText": "覆盖"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("already contains"),
            "{}",
            execution.summary
        );
        assert!(!execution.side_effect_started);
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_reports_cell_coordinates_that_do_not_exist() {
        let dir = temp_dir("docfill-range");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        for (arguments, expected) in [
            (
                json!({"operation": "fillCell", "table": 9, "row": 0, "column": 0, "newText": "x"}),
                "table 9 does not exist",
            ),
            (
                json!({"operation": "fillCell", "table": 0, "row": 9, "column": 0, "newText": "x"}),
                "row 9 is out of range",
            ),
            (
                json!({"operation": "fillCell", "table": 0, "row": 0, "column": 9, "newText": "x"}),
                "column 9 is out of range",
            ),
        ] {
            let execution = run_edit(&path, arguments, &ctx).expect("prepare");
            assert_eq!(execution.outcome, Outcome::Failed, "{}", execution.summary);
            assert!(
                execution.summary.contains(expected),
                "expected {expected:?} in {:?}",
                execution.summary
            );
        }
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- P0-c3: name the occurrence ---------------------------------------------

    #[test]
    fn doc_replace_replaces_one_named_occurrence_of_repeated_text() {
        let dir = temp_dir("docreplace-occurrence");
        let path = copy_fixture("duplicate.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({
                "oldText": "重复出现的文本",
                "newText": "第二次出现的文本",
                "occurrence": 2
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["details"]["occurrencesReplaced"], 1, "{report}");
        assert_eq!(
            text_of(&path, &ctx),
            "重复出现的文本\n第二次出现的文本",
            "only the named match may change"
        );
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(
            report["matchSummary"],
            "replaced occurrence 2 of 2; 1 other match left unchanged",
            "model-visible body: {}",
            String::from_utf8_lossy(execution.output.as_deref().expect("output"))
        );
    }

    #[test]
    fn doc_replace_replaces_every_occurrence_when_asked() {
        let dir = temp_dir("docreplace-all");
        let path = copy_fixture("duplicate.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({"oldText": "重复出现的文本", "newText": "统一改写", "all": true}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["details"]["occurrencesReplaced"], 2, "{report}");
        assert_eq!(report["paragraphsAfter"], report["paragraphsBefore"]);
        assert_eq!(text_of(&path, &ctx), "统一改写\n统一改写");
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(
            report["matchSummary"], "replaced occurrences 1-2 of 2",
            "{report}"
        );
    }

    #[test]
    fn doc_replace_model_body_reports_a_unique_match() {
        let dir = temp_dir("docreplace-model-unique");
        let path = dir.join("unique.docx");
        write_paragraph_docx(&path, &["before"]);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_replace(&path, "before", "after", &ctx).expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(text_of(&path, &ctx), "after");
        let _ = std::fs::remove_dir_all(&dir);
        let report = read_json(&execution);
        assert_eq!(
            report["matchSummary"], "replaced occurrence 1 of 1",
            "{report}"
        );
    }

    #[test]
    fn doc_replace_model_body_reports_other_matches_left_by_a_first_match_edit() {
        let dir = temp_dir("docreplace-model-first");
        let path = dir.join("first.docx");
        write_paragraph_docx(&path, &["before", "before", "before"]);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({"oldText": "before", "newText": "after", "occurrence": 1}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(text_of(&path, &ctx), "after\nbefore\nbefore");
        let _ = std::fs::remove_dir_all(&dir);
        let report = read_json(&execution);
        assert_eq!(
            report["matchSummary"], "replaced occurrence 1 of 3; 2 other matches left unchanged",
            "{report}"
        );
    }

    #[test]
    fn doc_replace_refuses_an_occurrence_beyond_the_number_of_matches() {
        let dir = temp_dir("docreplace-occurrence-range");
        let path = copy_fixture("duplicate.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        let execution = run_edit(
            &path,
            json!({"oldText": "重复出现的文本", "newText": "x", "occurrence": 3}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("matches 2 time(s)"),
            "the refusal must report the real count: {}",
            execution.summary
        );
        assert_eq!(std::fs::read(&path).expect("bytes"), before);
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- the summary says which occurrence, out of how many ---------------------

    /// `replaced 1 match(es)` hid that more matches existed: a model repeating
    /// `occurrence: 1` could not tell from the result that it kept rewriting the
    /// first one. The summary now names the occurrence and the count from before
    /// this edit.
    #[test]
    fn doc_replace_summary_names_the_written_occurrence_out_of_the_match_count() {
        let dir = temp_dir("docreplace-summary-occurrence");
        let path = copy_fixture("duplicate.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        let second = run_edit(
            &path,
            json!({"oldText": "重复出现的文本", "newText": "第二次出现的文本", "occurrence": 2}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
        assert!(
            second.summary.contains("replaced occurrence 2 of 2"),
            "the summary must name the occurrence out of every match: {}",
            second.summary
        );

        // One match is left, so the total is 1 rather than the 2 of the first call.
        let first = run_edit(
            &path,
            json!({"oldText": "重复出现的文本", "newText": "第一次出现的文本", "occurrence": 1}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
        assert!(
            first.summary.contains("replaced occurrence 1 of 1"),
            "the total is what the document held before this edit: {}",
            first.summary
        );
        assert_eq!(text_of(&path, &ctx), "第一次出现的文本\n第二次出现的文本");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_summary_names_a_unique_match_and_an_all_edit() {
        let dir = temp_dir("docreplace-summary-all");
        let ctx = context(&dir, "operation:docreplace");

        let unique = copy_fixture("template.docx", &dir);
        assert_eq!(run_read(&unique, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &unique,
            json!({"oldText": "结尾段落", "newText": "结尾"}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert!(
            execution.summary.contains("replaced occurrence 1 of 1"),
            "{}",
            execution.summary
        );

        let every = dir.join("every.docx");
        write_paragraph_docx(&every, &["重复出现的文本", "重复出现的文本"]);
        assert_eq!(run_read(&every, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &every,
            json!({"oldText": "重复出现的文本", "newText": "统一改写", "all": true}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert!(
            execution.summary.contains("replaced occurrences 1-2 of 2"),
            "{}",
            execution.summary
        );
        assert_eq!(text_of(&every, &ctx), "统一改写\n统一改写");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The loop the real model ran: the same `occurrence: 1` call three times on a
    /// phrase that appears three times. Every call rewrites the first match still
    /// present — nothing advances by itself — and the summary keeps the pre-edit
    /// total, so the result says `1 of 3`, then `1 of 2`, then `1 of 1`.
    #[test]
    fn doc_replace_repeated_identical_calls_do_not_advance_past_the_first_match() {
        let dir = temp_dir("docreplace-repeat-calls");
        let path = dir.join("triple.docx");
        write_paragraph_docx(
            &path,
            &["重复出现的文本", "重复出现的文本", "重复出现的文本"],
        );
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        for (round, expected) in [
            "replaced occurrence 1 of 3",
            "replaced occurrence 1 of 2",
            "replaced occurrence 1 of 1",
        ]
        .into_iter()
        .enumerate()
        {
            let execution = run_edit(
                &path,
                json!({
                    "oldText": "重复出现的文本",
                    "newText": format!("第{}次改的文本", round + 1),
                    "occurrence": 1
                }),
                &ctx,
            )
            .expect("prepare");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "round {}: {}",
                round + 1,
                execution.summary
            );
            assert!(
                execution.summary.contains(expected),
                "round {} must report {expected:?}: {}",
                round + 1,
                execution.summary
            );
        }
        assert_eq!(
            text_of(&path, &ctx),
            "第1次改的文本\n第2次改的文本\n第3次改的文本"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The repeated-call loop that actually happened: the model kept the phrase and
    /// appended a line under it, so `newText` still held `oldText`.
    ///
    /// That edit removes nothing from the document, so the matches and their positions
    /// do not move: three calls of `occurrence: 1` write the first paragraph three times
    /// and every summary says `1 of 3`. The shrink to `1 of 2`, `1 of 1` only happens
    /// when the replacement takes the old text away. Three places are written by one
    /// call each — `occurrence: 1`, then `2`, then `3` — which the second half runs.
    #[test]
    fn doc_replace_appending_to_the_matched_text_keeps_every_occurrence_where_it_was() {
        let dir = temp_dir("docreplace-append");
        let ctx = context(&dir, "operation:docreplace");
        let old = "重复出现的文本";
        let appended = "重复出现的文本\n补充说明";

        let repeated = dir.join("repeated.docx");
        write_paragraph_docx(&repeated, &[old, old, old]);
        assert_eq!(run_read(&repeated, &ctx).outcome, Outcome::Succeeded);
        for round in 1..=3 {
            let execution = run_edit(
                &repeated,
                json!({"oldText": old, "newText": appended, "occurrence": 1}),
                &ctx,
            )
            .expect("prepare");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "round {round}: {}",
                execution.summary
            );
            assert!(
                execution.summary.contains("replaced occurrence 1 of 3"),
                "round {round}: newText still contains oldText, so the count cannot shrink \
                 and the summary must keep saying 1 of 3: {}",
                execution.summary
            );
        }
        assert_eq!(
            text_of(&repeated, &ctx),
            "重复出现的文本\n补充说明\n补充说明\n补充说明\n重复出现的文本\n重复出现的文本",
            "three calls of occurrence 1 wrote the first paragraph three times"
        );

        let named = dir.join("named.docx");
        write_paragraph_docx(&named, &[old, old, old]);
        assert_eq!(run_read(&named, &ctx).outcome, Outcome::Succeeded);
        for (round, expected) in [
            "replaced occurrence 1 of 3",
            "replaced occurrence 2 of 3",
            "replaced occurrence 3 of 3",
        ]
        .into_iter()
        .enumerate()
        {
            let execution = run_edit(
                &named,
                json!({"oldText": old, "newText": appended, "occurrence": round + 1}),
                &ctx,
            )
            .expect("prepare");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "round {}: {}",
                round + 1,
                execution.summary
            );
            assert!(
                execution.summary.contains(expected),
                "round {} must report {expected:?}: {}",
                round + 1,
                execution.summary
            );
        }
        assert_eq!(
            text_of(&named, &ctx),
            "重复出现的文本\n补充说明\n重复出现的文本\n补充说明\n重复出现的文本\n补充说明",
            "one call per place writes all three paragraphs"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The model reads the schema before it calls; the rule that a repeated phrase
    /// needs an occurrence taken from `doc.read`, and that the tool never moves to
    /// the next match by itself, has to be there rather than only in a refusal.
    #[test]
    fn the_occurrence_schema_says_where_the_number_comes_from() {
        let parameters = DocReplace.descriptor().parameters;
        let occurrence = parameters["properties"]["occurrence"]["description"]
            .as_str()
            .unwrap_or_default();
        assert!(
            occurrence.contains("doc.read"),
            "the occurrence description must point at doc.read: {occurrence}"
        );
        assert!(
            occurrence.contains("does not advance")
                || occurrence.contains("never advances")
                || occurrence.contains("no advance"),
            "it must say the count is not carried over between calls: {occurrence}"
        );
        let old_text = parameters["properties"]["oldText"]["description"]
            .as_str()
            .unwrap_or_default();
        assert!(
            old_text.contains("occurrence"),
            "oldText must mention that a repeated phrase is named by occurrence: {old_text}"
        );
        let description = DocReplace.descriptor().description;
        assert!(
            description.contains("occurrence"),
            "the tool description must mention naming a repeated match: {description}"
        );
    }

    /// The guidance has to cover the edit that keeps the old text, because that is the
    /// one the real model made and the only loop the old wording described was the one
    /// where the count shrinks. It also has to say that independent edits belong in one
    /// response: reading the document again after every single replacement is a round
    /// trip per edit.
    #[test]
    fn the_occurrence_guidance_covers_the_edit_that_keeps_the_old_text() {
        let parameters = DocReplace.descriptor().parameters;
        let occurrence = parameters["properties"]["occurrence"]["description"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            occurrence.contains("still contains `oldText`"),
            "the description must name the case where newText keeps oldText: {occurrence}"
        );
        assert!(
            occurrence.contains("nothing is removed") || occurrence.contains("does not shrink"),
            "it must say the count cannot shrink in that case: {occurrence}"
        );
        assert!(
            occurrence.contains("`occurrence: 1`, `2` and `3`"),
            "it must name the numbers to use for three places: {occurrence}"
        );
        let description = DocReplace.descriptor().description;
        assert!(
            description.contains("one response"),
            "the tool description must say independent edits go out together: {description}"
        );
    }

    // -- P0-c5: a fill writes the field, not the line ---------------------------

    /// The real-model run on a large document rewrote `地　　点：北京` whole when it
    /// only had to change `北京`, and the run of alignment spaces came back as one.
    /// The package was structurally identical, so nothing refused it — the only
    /// place to say "the value goes in, the line does not come back" is the prose
    /// the model reads while composing the call: the operation it picks and the
    /// field it fills.
    #[test]
    fn the_replace_schema_says_a_fill_writes_the_value_and_not_the_line() {
        let parameters = DocReplace.descriptor().parameters;
        for (name, description) in [
            (
                "operation",
                parameters["properties"]["operation"]["description"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
            ),
            (
                "newText",
                parameters["properties"]["newText"]["description"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
            ),
        ] {
            assert!(
                description.contains("value"),
                "{name} must say what a fill puts in the blank: {description}"
            );
            assert!(
                description.contains("whole line"),
                "{name} must name the mistake — rewriting the whole line: {description}"
            );
            assert!(
                description.contains("spacing")
                    || description.contains("whitespace")
                    || description.contains("spaces"),
                "{name} must say the existing alignment spaces stay: {description}"
            );
            assert!(
                description.contains("one response"),
                "{name} must say independent edits go out together: {description}"
            );
        }
        let new_text = parameters["properties"]["newText"]["description"]
            .as_str()
            .unwrap_or_default();
        assert!(
            new_text.contains("character for character") || new_text.contains("verbatim"),
            "newText must say the text is written as it was given: {new_text}"
        );
    }

    /// The prose above is a promise the runtime has to keep. A line whose fields are
    /// aligned with runs of U+3000 is the shape the real document had; naming the
    /// value as `oldText` has to leave every one of those spaces where it was, and a
    /// space inside `newText` has to reach the document as many times as it was
    /// typed.
    #[test]
    fn filling_a_value_leaves_the_alignment_spaces_around_it_alone() {
        let dir = temp_dir("docfill-alignment");
        let path = dir.join("form.docx");
        let line = "地　　点：北京　　时　　间：2025年3月";
        write_paragraph_docx(&path, &[line]);
        let ctx = context(&dir, "operation:docfill");
        assert!(
            text_of(&path, &ctx).contains(line),
            "doc.read has to report the spacing as it is written, or the model cannot \
             name the value without retyping the line"
        );

        let execution = run_edit(&path, json!({"oldText": "北京", "newText": "上海"}), &ctx)
            .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let after = text_of(&path, &ctx);
        assert_eq!(
            after, "地　　点：上海　　时　　间：2025年3月",
            "only the value changed; the alignment spaces around it stayed"
        );
        assert_eq!(
            document_xml(&path).matches('\u{3000}').count(),
            6,
            "the document.xml still carries all six alignment spaces"
        );

        let execution = run_edit(
            &path,
            json!({"oldText": "上海", "newText": "  上海　浦东"}),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(
            text_of(&path, &ctx),
            "地　　点：  上海　浦东　　时　　间：2025年3月",
            "the spaces inside newText are written as many times as they were typed"
        );

        // A space at the edge of the run is the case Word's default drops, and the one
        // the schema promises survives: the value is written with xml:space=preserve
        // and doc.read reports it back untrimmed.
        let edge = dir.join("edge.docx");
        write_paragraph_docx(&edge, &["签名"]);
        assert_eq!(text_of(&edge, &ctx), "签名");
        let execution = run_edit(
            &edge,
            json!({"oldText": "签名", "newText": "  签名　栏"}),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(
            text_of(&edge, &ctx),
            "  签名　栏",
            "a leading space is written, not trimmed"
        );
        assert!(
            document_xml(&edge).contains("xml:space=\"preserve\""),
            "a value that starts with a space needs xml:space=preserve, or Word drops it"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- P0-c6: the alignment a field line is built out of must survive ----------

    /// The real-model run on a large document rewrote `实验时间：  年 月 日` whole, as
    /// `实验时间：2026年…`, and the two spaces that held the blank open were gone — with
    /// the packaging structurally intact, so nothing refused it. Filling the value was
    /// the fix; naming the whole line in `oldText` and sending a whole line back is the
    /// call that keeps doing it, so that shape is refused before anything is written.
    /// The place line is the same defect one construct over: the label is aligned with
    /// U+3000 runs, and a retype collapses them.
    #[test]
    fn a_field_line_sent_back_whole_without_its_alignment_is_refused() {
        let dir = temp_dir("docfill-layout-guard");
        let ctx = context(&dir, "operation:docfill");
        let date = "实验时间：  年 月 日";
        let place = "地　　点：北京";
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[date, place]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        assert_eq!(text_of(&path, &ctx), format!("{date}\n{place}"));
        let before = std::fs::read(&path).expect("bytes");

        for (old, new) in [(date, "实验时间：2026年3月5日"), (place, "地点：北京")] {
            let error = run_edit(&path, json!({"oldText": old, "newText": new}), &ctx)
                .expect_err("a field line sent back whole must be refused");
            assert_eq!(error.class, ErrorClass::InvalidInput, "{}", error.message);
            assert!(
                error.message.contains("Nothing was written"),
                "the refusal must say nothing was written: {}",
                error.message
            );
            assert!(
                error.message.contains("value") && error.message.contains("line"),
                "the refusal must say to replace the value, not the line: {}",
                error.message
            );
            assert!(
                !error.message.contains("allowWhitespaceChange"),
                "the silent opt-out is gone; the reported one is `reflow`: {}",
                error.message
            );
            assert_eq!(
                std::fs::read(&path).expect("bytes"),
                before,
                "a refused layout change writes nothing"
            );
        }
        assert_eq!(
            text_of(&path, &ctx),
            format!("{date}\n{place}"),
            "both lines are still exactly what they were"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A field line that really is being re-laid-out is a legitimate edit: the guard exists
    /// so that a *fill* does not retype the line, not so that a document can never be
    /// re-formatted. `reflow: true` is the caller saying so; the answer then reports
    /// exactly which alignment runs the replacement took away.
    #[test]
    fn doc_replace_reflows_a_field_line_when_the_call_asks_for_it() {
        let dir = temp_dir("docfill-reflow");
        let ctx = context(&dir, "operation:docfill");
        let date = "实验时间：  年 月 日";
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[date]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        let error = run_edit(
            &path,
            json!({"oldText": date, "newText": "实验时间：2026年3月5日"}),
            &ctx,
        )
        .expect_err("without the switch the refusal stands");
        assert!(
            error.message.contains("reflow"),
            "the refusal must name the argument that means it was asked for: {}",
            error.message
        );

        let execution = run_edit(
            &path,
            json!({
                "oldText": date,
                "newText": "实验时间：2026年3月5日",
                "reflow": true,
            }),
            &ctx,
        )
        .expect("prepare doc.replace with reflow");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(
            text_of(&path, &ctx),
            "实验时间：2026年3月5日",
            "the re-laid-out line is the one the caller sent"
        );
        assert!(
            execution.summary.contains("reflow"),
            "the answer must say the layout was changed on purpose: {}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["reflow"]["removedRuns"],
            json!("2xU+0020"),
            "the answer must state which alignment runs went: {report}"
        );
        assert_eq!(report["reflow"]["label"], json!("实验时间"), "{report}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The guard is about a line coming back whole, so the edit that keeps `oldText`
    /// inside `newText` — "keep this line, put a note under it" — removes nothing and
    /// must run as before, labelled field or not.
    #[test]
    fn the_layout_guard_leaves_the_edit_that_keeps_the_old_text_alone() {
        let dir = temp_dir("docfill-layout-append");
        let ctx = context(&dir, "operation:docfill");
        let date = "实验时间：  年 月 日";
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[date]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        let appended = format!("{date}\n补充说明：另行通知");
        let execution = run_edit(&path, json!({"oldText": date, "newText": appended}), &ctx)
            .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(
            text_of(&path, &ctx),
            appended,
            "newText kept oldText whole, so the alignment never left the document"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Body text carries no field label, and a one-space word break is not alignment:
    /// neither is refused, so the guard cannot grow into a whitespace police over
    /// ordinary prose. A labelled line whose replacement keeps the runs is not a
    /// retype either.
    #[test]
    fn the_layout_guard_does_not_reach_body_text_or_a_spacing_preserving_retype() {
        let dir = temp_dir("docfill-layout-body");
        let ctx = context(&dir, "operation:docfill");

        let body = dir.join("body.docx");
        write_paragraph_docx(&body, &["正文  这一段"]);
        assert_eq!(run_read(&body, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &body,
            json!({"oldText": "正文  这一段", "newText": "正文 这一段"}),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "text without a field label is body text: {}",
            execution.summary
        );
        assert_eq!(text_of(&body, &ctx), "正文 这一段");

        let form = dir.join("form.docx");
        write_paragraph_docx(&form, &["实验时间：2025年3月", "实验时间：  年 月 日"]);
        assert_eq!(run_read(&form, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &form,
            json!({"oldText": "实验时间：2025年3月", "newText": "实验时间：2026年3月"}),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "a line with no run of two spaces has no alignment to lose: {}",
            execution.summary
        );

        let execution = run_edit(
            &form,
            json!({
                "oldText": "实验时间：  年 月 日",
                "newText": "实验时间：  2026年3月5日",
                "occurrence": 1,
            }),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "the two spaces survived, so this is a fill and not a retype: {}",
            execution.summary
        );
        assert_eq!(
            text_of(&form, &ctx),
            "实验时间：2026年3月\n实验时间：  2026年3月5日"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The selector names which match the call makes, and the paragraph that match lands
    /// in is what answers: the same fragment is alignment inside a field line and ordinary
    /// spacing in the note under it, so `occurrence: 1` is refused and `occurrence: 2` is
    /// not. A guard that looked at every match instead of the chosen one would refuse the
    /// note as well.
    #[test]
    fn the_layout_guard_answers_for_the_paragraph_the_match_lands_in() {
        let dir = temp_dir("docfill-layout-occurrence");
        let ctx = context(&dir, "operation:docfill");
        let field = "实验时间：  年 月 日";
        let note = "备注  年 月 日  另行通知";
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[field, note]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");

        let error = run_edit(
            &path,
            json!({
                "oldText": "  年 月 日",
                "newText": "2026年3月5日",
                "occurrence": 1,
            }),
            &ctx,
        )
        .expect_err("the first match sits in the field line");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{}", error.message);
        assert!(
            error.message.contains("实验时间"),
            "the refusal must name the field line the match sits in: {}",
            error.message
        );
        assert_eq!(std::fs::read(&path).expect("bytes"), before);

        let execution = run_edit(
            &path,
            json!({
                "oldText": "  年 月 日",
                "newText": "2026年3月5日",
                "occurrence": 2,
            }),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "the second match is body text, which the guard leaves alone: {}",
            execution.summary
        );
        assert_eq!(
            text_of(&path, &ctx),
            format!("{field}\n备注2026年3月5日  另行通知")
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A colon inside a line of code or inside a sentence does not make a field. Those
    /// paragraphs hold spaces too, and none of them are alignment, so the guard has no
    /// business in them: the runs may go.
    #[test]
    fn the_layout_guard_does_not_reach_code_or_prose_that_holds_a_colon() {
        let dir = temp_dir("docfill-layout-code");
        let ctx = context(&dir, "operation:docfill");
        let code = "let x = foo(a, b);   // 注意:  两个空格";
        let prose = "本次实验围绕材料性能展开，关键结论如下：样品在恒温条件下表现  稳定。";
        let path = dir.join("notes.docx");
        write_paragraph_docx(&path, &[code, prose]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        assert_eq!(text_of(&path, &ctx), format!("{code}\n{prose}"));

        let execution = run_edit(
            &path,
            json!({"oldText": "  两个空格", "newText": "两个空格"}),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "a line of code is not a field line: {}",
            execution.summary
        );

        let execution = run_edit(
            &path,
            json!({"oldText": "表现  稳定。", "newText": "表现稳定。"}),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "a sentence is not a field line: {}",
            execution.summary
        );
        assert_eq!(
            text_of(&path, &ctx),
            "let x = foo(a, b);   // 注意:两个空格\n\
             本次实验围绕材料性能展开，关键结论如下：样品在恒温条件下表现稳定。"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `allowWhitespaceChange: true` used to be the door out of the guard, which made the
    /// guard optional — and a guard the caller can switch off is switched off by the very
    /// call it was meant to stop. The parameter is gone: the same call carrying it is
    /// refused like any other, and nothing is written.
    #[test]
    fn the_removed_whitespace_opt_out_no_longer_writes_the_spacing() {
        let dir = temp_dir("docfill-layout-opt-out");
        let ctx = context(&dir, "operation:docfill");
        let date = "实验时间：  年 月 日";
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[date]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");

        for extra in [json!(true), json!("yes")] {
            let error = run_edit(
                &path,
                json!({
                    "oldText": date,
                    "newText": "实验时间：2026年3月5日",
                    "allowWhitespaceChange": extra,
                }),
                &ctx,
            )
            .expect_err("the removed argument must not open the door");
            assert_eq!(error.class, ErrorClass::InvalidInput, "{}", error.message);
            assert!(
                error.message.contains("Nothing was written"),
                "got {:?}",
                error.message
            );
            assert_eq!(
                std::fs::read(&path).expect("bytes"),
                before,
                "a refused layout change writes nothing"
            );
        }
        assert_eq!(text_of(&path, &ctx), date);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The case the whole-line guard missed. The model named the spaced-out blank of a
    /// date field — `          年       月         日`, a fragment with no colon of its own
    /// — and sent `2026年11月12日` back: the paragraph was `实验时间：` plus that blank,
    /// so 26 alignment characters left the document while a guard that only read
    /// `oldText` saw nothing to protect. The paragraph the match lands in is what says
    /// those runs are alignment.
    #[test]
    fn a_spaced_blank_sent_back_as_a_value_is_refused_and_filled_in_place_instead() {
        let dir = temp_dir("docfill-layout-blank");
        let ctx = context(&dir, "operation:docfill");
        let (year, month, day) = (" ".repeat(10), " ".repeat(7), " ".repeat(9));
        let line = format!("实验时间：{year}年{month}月{day}日");
        let blank = format!("{year}年{month}月{day}日");
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[line.as_str()]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        assert_eq!(text_of(&path, &ctx), line);
        assert_eq!(
            whitespace_chars(&line),
            26,
            "the blank is 26 alignment chars"
        );
        let before = std::fs::read(&path).expect("bytes");

        let error = run_edit(
            &path,
            json!({"oldText": blank, "newText": "2026年11月12日"}),
            &ctx,
        )
        .expect_err("the blank of a field line is alignment, not a value to replace");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{}", error.message);
        for needle in ["实验时间", "Nothing was written", "value", "blank"] {
            assert!(
                error.message.contains(needle),
                "the refusal must say {needle}: {}",
                error.message
            );
        }
        assert_eq!(
            std::fs::read(&path).expect("bytes"),
            before,
            "a refused layout change writes nothing"
        );
        assert_eq!(text_of(&path, &ctx), line);

        // Filling the blank in place is the call the guard leaves alone: one part at a
        // time, and every run stays where it was.
        for (old, new) in [("年", "2026年"), ("月", "11月"), ("日", "12日")] {
            let execution = run_edit(&path, json!({"oldText": old, "newText": new}), &ctx)
                .expect("prepare doc.replace");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "{}",
                execution.summary
            );
        }
        let filled = format!("实验时间：{year}2026年{month}11月{day}12日");
        assert_eq!(text_of(&path, &ctx), filled);
        assert_eq!(
            whitespace_chars(&filled),
            26,
            "the alignment survived the fill"
        );

        // A Word document aligns with U+3000 as often as with U+0020, and the guard counts
        // both: what protects the blank is that it is a run, not which space was typed.
        let wide = dir.join("wide.docx");
        let wide_blank = "\u{3000}\u{3000}\u{3000}年\u{3000}\u{3000}月\u{3000}\u{3000}日";
        write_paragraph_docx(&wide, &[&format!("实验时间：{wide_blank}")]);
        assert_eq!(run_read(&wide, &ctx).outcome, Outcome::Succeeded);
        let error = run_edit(
            &wide,
            json!({"oldText": wide_blank, "newText": "2026年11月12日"}),
            &ctx,
        )
        .expect_err("U+3000 runs are alignment too");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{}", error.message);
        assert!(
            error.message.contains("U+3000"),
            "the refusal must name the run it protects: {}",
            error.message
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The guard belongs to text replacement: inserting paragraphs after a labelled
    /// line writes new text and removes none, so the anchor's spacing is not its
    /// business.
    #[test]
    fn the_layout_guard_only_governs_the_text_replacement() {
        let dir = temp_dir("docfill-layout-insert");
        let ctx = context(&dir, "operation:docfill");
        let date = "实验时间：  年 月 日";
        let path = dir.join("form.docx");
        write_paragraph_docx(&path, &[date]);
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        let execution = run_edit(
            &path,
            json!({
                "operation": "insertParagraphs",
                "anchorText": date,
                "newText": "补充说明：另行通知",
            }),
            &ctx,
        )
        .expect("prepare doc.replace");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(text_of(&path, &ctx), format!("{date}\n补充说明：另行通知"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The model reads the schema before it calls, so the refusal and the one way through
    /// have to be announced there. The opt-out that used to exist was silent — it turned the
    /// guard off and said nothing about what was lost; `reflow` is the opposite: off by
    /// default, and when it is on the answer reports the runs the replacement removed.
    #[test]
    fn the_layout_guard_is_in_the_schema_with_a_reported_way_through() {
        let descriptor = DocReplace.descriptor();
        let parameters = descriptor.parameters.clone();
        assert!(
            parameters["properties"]
                .get("allowWhitespaceChange")
                .is_none(),
            "the silent opt-out must not come back as a property: {parameters}"
        );
        assert!(
            !parameters.to_string().contains("allowWhitespaceChange"),
            "no part of the schema may announce the silent opt-out: {parameters}"
        );
        assert_eq!(
            parameters["properties"]["reflow"]["type"], "boolean",
            "the way through must be a declared boolean: {parameters}"
        );
        assert!(
            parameters["properties"]["reflow"]["description"]
                .as_str()
                .unwrap_or_default()
                .contains("removedRuns"),
            "the schema must say the answer reports what was removed: {parameters}"
        );
        for section in [
            parameters["properties"]["operation"]["description"]
                .as_str()
                .unwrap_or_default()
                .to_string(),
            descriptor.description,
        ] {
            assert!(
                section.contains("refused"),
                "the prose the model reads must announce the refusal: {section}"
            );
            assert!(
                section.contains("spaces") || section.contains("spacing"),
                "it must say what is protected: {section}"
            );
            assert!(
                section.contains("value"),
                "it must point at the value-only call: {section}"
            );
            assert!(
                section.contains("reflow"),
                "it must name the call that does mean a re-layout: {section}"
            );
            assert!(
                !section.contains("allowWhitespaceChange"),
                "it must not name a switch the model does not have: {section}"
            );
        }
    }

    // -- P0-c4: a newline is a line break ---------------------------------------

    /// `newText` with `\n` used to be written as the two characters `\` and `n`. A
    /// line break is what the caller asked for; the paragraph count stays the same,
    /// because a text replacement may not restructure the document (a caller who wants
    /// new paragraphs uses `insertParagraphs`).
    #[test]
    fn doc_replace_writes_a_real_line_break_for_a_newline() {
        let dir = temp_dir("docreplace-linebreak");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let execution = run_edit(
            &path,
            json!({"oldText": "结尾段落", "newText": "结尾段落\n第二行"}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["paragraphsAfter"], report["paragraphsBefore"],
            "a line break stays inside one paragraph: {report}"
        );
        let after_xml = document_xml(&path);
        assert!(
            after_xml.contains("<w:br/>"),
            "the newline must become a real break element"
        );
        assert!(
            !after_xml.contains("\\n"),
            "a literal backslash-n must not be written into the document"
        );
        let after_text = text_of(&path, &ctx);
        assert!(after_text.contains("结尾段落\n第二行"), "{after_text:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A phrase that spans a line break reads as `"a\nb"` in `doc.read`; the writer has
    /// to see the same string, or a document can be read but never edited there.
    #[test]
    fn doc_replace_matches_across_a_line_break_it_created() {
        let dir = temp_dir("docreplace-across-break");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docreplace");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let first = run_edit(
            &path,
            json!({"oldText": "结尾段落", "newText": "结尾段落\n第二行"}),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
        let second = run_edit(
            &path,
            json!({"oldText": "结尾段落\n第二行", "newText": "改好的结尾"}),
            &ctx,
        )
        .expect("prepare the second edit");
        assert_eq!(
            second.outcome,
            Outcome::Succeeded,
            "a phrase across a break must be editable: {}",
            second.summary
        );
        let after_text = text_of(&path, &ctx);
        assert!(after_text.contains("改好的结尾"), "{after_text:?}");
        assert!(!after_text.contains("第二行"), "{after_text:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `fillCell` has exactly two ways to name its target, and the *schema* has to say
    /// so: the runtime already refuses "both" and "neither", but a model composing the
    /// call reads the schema and the descriptions, not the refusal (which it can only
    /// see after making the mistake). The rule therefore lives in the schema as an
    /// `allOf`/`if`/`then` branch and is restated in the operation's prose.
    #[test]
    fn the_fill_cell_schema_states_the_one_of_two_rule() {
        let parameters = DocReplace.descriptor().parameters;
        let branches = parameters["allOf"]
            .as_array()
            .expect("per-operation rules live in the schema");
        let fill = branches
            .iter()
            .find(|branch| branch["if"]["properties"]["operation"]["const"] == "fillCell")
            .expect("fillCell has a rule of its own");
        let choices = fill["then"]["oneOf"]
            .as_array()
            .expect("fillCell's target is a one-of-two choice");
        assert_eq!(choices.len(), 2, "{choices:?}");
        let requires_label = choices
            .iter()
            .any(|choice| choice["required"] == json!(["label"]));
        let requires_coordinates = choices
            .iter()
            .any(|choice| choice["required"] == json!(["table", "row", "column"]));
        assert!(requires_label, "one branch must be the label: {choices:?}");
        assert!(
            requires_coordinates,
            "the other branch must be the three coordinates together: {choices:?}"
        );

        // The prose the model actually reads has to agree with the schema.
        let description = parameters["properties"]["operation"]["description"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            description.contains("label") && description.contains("table"),
            "the operation description must name both ways: {description:?}"
        );
        let label_description = parameters["properties"]["label"]["description"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            label_description.contains("instead") || label_description.contains("not both"),
            "the label description must exclude the coordinates: {label_description:?}"
        );
    }

    /// The runtime half of the same rule: both, neither, and a partial coordinate set
    /// are refused before anything is written, with a message that says what is missing.
    #[test]
    fn doc_replace_refuses_a_cell_target_that_is_neither_or_both() {
        let dir = temp_dir("docfill-target");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before = std::fs::read(&path).expect("bytes");
        for (arguments, expected) in [
            (
                json!({
                    "operation": "fillCell",
                    "label": "学生姓名：",
                    "table": 0,
                    "row": 0,
                    "column": 1,
                    "newText": "张三"
                }),
                "not both",
            ),
            (
                json!({"operation": "fillCell", "newText": "张三"}),
                "either",
            ),
            (
                json!({
                    "operation": "fillCell",
                    "table": 0,
                    "row": 0,
                    "newText": "张三"
                }),
                "table",
            ),
        ] {
            let error = run_edit(&path, arguments.clone(), &ctx)
                .expect_err(&format!("{arguments} must be refused before dispatch"));
            assert_eq!(error.class, ErrorClass::InvalidInput, "{arguments}");
            assert!(
                error.message.contains(expected),
                "{arguments}: expected {expected:?} in {:?}",
                error.message
            );
        }
        assert_eq!(
            std::fs::read(&path).expect("bytes"),
            before,
            "a refused target writes nothing"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn doc_read_long_ocr_metadata_leaves_a_live_text_cursor() {
        let dir = temp_dir("docread-ocr-metadata");
        let path = dir.join("scan.pdf");
        std::fs::write(&path, drawn_page_pdf()).unwrap();
        let body = "识别文字：甲乙丙丁。".repeat(3_000);
        let blocks =
            vec![json!({"text": "识别文字：甲乙丙丁。", "box": [[0, 0], [2, 2]]}); 3_000];
        let reply = dir.join("reply.json");
        std::fs::write(
            &reply,
            serde_json::to_vec(&json!({
                "type": "reply", "version": crate::doc_worker::DOC_WORKER_PROTOCOL, "status": "ok",
                "capabilities": {"render": true, "ocr": true},
                "pages": [{"page": 1, "basis": "ocr_text", "text": body, "blocks": blocks,
                           "renderSha256": "fixture-image-digest"}]
            }))
            .unwrap(),
        )
        .unwrap();
        let worker = DocumentWorker::parse(&json!({
            "command": ["python", "-c", "import sys; sys.stdin.buffer.readline(); print(open(sys.argv[1], encoding='utf-8').read().encode('ascii', 'backslashreplace').decode('ascii'))", normalized(&reply)],
            "formats": ["pdf"], "render": true, "ocr": true
        })).unwrap();
        let tool = DocRead::with_workers(vec![worker], None);
        let ctx = context(&dir, "operation:docread-ocr-metadata");
        let mut start = 0;
        let mut seen = String::new();
        for _ in 0..8 {
            let args = json!({"path": normalized(&path), "startChar": start});
            let prepared = tool.prepare(&args, &ctx).unwrap();
            let result = tool
                .execute(&prepared, ctx.clone(), CancelToken::new())
                .await;
            assert_eq!(result.outcome, Outcome::Succeeded, "{}", result.summary);
            let output = result.output.as_deref().unwrap();
            let report = read_json(&result);
            let chars = std::str::from_utf8(output).unwrap().chars().count();
            assert!(chars <= DELIVERED_TOOL_TEXT_CHARS && output.len() <= tool.descriptor().max_output_bytes as usize,
                "OCR envelope exceeds delivery budget: {} bytes, {chars} chars, start={start}, next={}", output.len(), report["nextStartChar"]);
            assert_eq!(report["pages"][0]["basis"], "ocr_text");
            assert_eq!(report["pages"][0]["renderSha256"], "fixture-image-digest");
            assert_eq!(report["pages"][0]["blocksOmitted"], blocks.len());
            assert_eq!(report["pageStarts"][0]["startChar"], 0);
            let page = report["text"].as_str().unwrap();
            assert!(!page.is_empty());
            seen.push_str(page);
            let end = start + page.chars().count();
            assert!(!result.summary.contains("startChar="), "{}", result.summary);
            eprintln!(
                "OCR: {} bytes, {chars} chars, {start} -> {end}",
                output.len()
            );
            if report["hasMore"] == false {
                assert_eq!(report["nextStartChar"], Value::Null);
                break;
            }
            assert_eq!(report["nextStartChar"], end);
            start = end;
        }
        assert_eq!(seen, body);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The character-based text page must fit the tool's separate byte budget, including
    /// the envelope, while still telling the model how to continue.
    #[test]
    fn doc_read_never_returns_more_bytes_than_it_declares() {
        let dir = temp_dir("docread-byte-budget");
        let path = dir.join("long.md");
        let body: String = (0..9_000)
            .map(|index| format!("第{index}段：这一段用来把文档撑过工具声明的字节预算。\n"))
            .collect();
        std::fs::write(&path, &body).expect("write");
        let ctx = context(&dir, "operation:docread");
        let limit = DocRead::default().descriptor().max_output_bytes as usize;
        let execution = run_read(&path, &ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let output = execution.output.clone().unwrap_or_default();
        assert!(
            output.len() <= limit,
            "the envelope is {} bytes against the {} its descriptor declares",
            output.len(),
            limit
        );
        // Shrinking must not make the answer useless: the page still says the document
        // continues, where, and how long it is.
        let report = read_json(&execution);
        assert_eq!(report["hasMore"], true, "{report:.300}");
        assert!(
            report["nextStartChar"].as_u64().unwrap_or(0) > 0,
            "{report:.300}"
        );
        assert!(
            report["totalChars"].as_u64().unwrap_or(0) > report["chars"].as_u64().unwrap_or(0),
            "{report:.300}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doc_replace_is_registered_as_a_write_tool_that_needs_an_approval() {
        let descriptor = DocReplace.descriptor();
        assert_eq!(descriptor.name, "doc.replace");
        assert_eq!(descriptor.effect_class, EffectClass::Write);
        assert!(descriptor.effect_class.is_mutating());
        assert_eq!(
            descriptor.approval_requirement,
            ApprovalRequirement::OnMutation
        );
        let reader = DocRead::default().descriptor();
        assert_eq!(reader.effect_class, EffectClass::Read);
        assert!(reader.read_only);
        assert_eq!(reader.approval_requirement, ApprovalRequirement::None);
    }

    /// The page has to survive the *delivery* layer, not just this tool's own byte
    /// budget.
    ///
    /// `pet-context` hands the model at most 24,000 characters of a tool result and marks
    /// the cut (`MAX_TOOL_TEXT_CHARS`, `clamp_with_marker`). A page that fits the 128 KiB
    /// this tool declares can still be longer than that — a CJK page of 24,000 characters
    /// is only about 72 KiB — and a cut page is worse than a small one: the model sees
    /// part of it while `hasMore`/`nextStartChar` describe all of it, so following the
    /// reported offset skips exactly the characters that were dropped. Both budgets
    /// therefore bound the page, which is what keeps "nextStartChar is the first character
    /// the model has not seen" true.
    #[test]
    fn a_page_never_outgrows_what_the_delivery_layer_hands_the_model() {
        let dir = temp_dir("docread-delivery");
        let path = dir.join("report.md");
        let body = "这一段用来把文档撑过交付层的字符上限，并保证分页续读不丢字。\n".repeat(760);
        std::fs::write(&path, &body).expect("write");
        let ctx = context(&dir, "operation:docdelivery");
        let source: Vec<char> = body.chars().collect();

        let mut seen = String::new();
        let mut start = 0usize;
        let mut pages = 0usize;
        for _ in 0..64 {
            pages += 1;
            let execution =
                run_read_with(&path, json!({"startChar": start}), &ctx).expect("prepare doc.read");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "{}",
                execution.summary
            );
            let output = execution.output.clone().unwrap_or_default();
            let envelope_chars = String::from_utf8_lossy(&output).chars().count();
            assert!(
                envelope_chars <= DELIVERED_TOOL_TEXT_CHARS,
                "the delivery layer cuts a tool result at {DELIVERED_TOOL_TEXT_CHARS} characters; \
                 this answer is {envelope_chars}, so its tail would be dropped while the report \
                 still says it all arrived"
            );
            let report = read_json(&execution);
            let page_start = report["startChar"].as_u64().expect("startChar") as usize;
            assert_eq!(
                page_start, start,
                "each page must begin where the previous one ended"
            );
            let text = report["text"].as_str().expect("text").to_string();
            let returned = text.chars().count();
            assert_eq!(report["chars"].as_u64().unwrap_or(0) as usize, returned);
            let expected: String = source.iter().skip(page_start).take(returned).collect();
            assert_eq!(
                text, expected,
                "the page must be the document at the offset it reports"
            );
            seen.push_str(&text);
            if report["hasMore"] == json!(true) {
                let next = report["nextStartChar"].as_u64().expect("nextStartChar") as usize;
                assert_eq!(next, page_start + returned, "no gap and no overlap");
                start = next;
            } else {
                assert_eq!(report["nextStartChar"], Value::Null, "{report:.300}");
                assert_eq!(
                    page_start + returned,
                    source.len(),
                    "the last page ends the document"
                );
                break;
            }
        }
        assert_eq!(
            seen.chars().count(),
            source.len(),
            "the pages cover the whole document"
        );
        assert!(
            seen == body,
            "concatenated pages are the document, character for character"
        );
        assert!(
            pages >= 2,
            "the document is longer than one delivered page, so this must have paged: {pages}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The other side of the same rule: a document that fits one *delivered* page is
    /// still one page. Without this, "shrink until it fits" could quietly turn every read
    /// into a paging exercise.
    #[test]
    fn a_document_that_fits_one_delivered_page_is_not_paged() {
        let dir = temp_dir("docread-one-page");
        let path = dir.join("short.md");
        let body = "这一段用来确认一份够一页的文档不会被无谓地切页。\n".repeat(840);
        std::fs::write(&path, &body).expect("write");
        let ctx = context(&dir, "operation:doconepage");
        let execution = run_read(&path, &ctx);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let output = execution.output.clone().unwrap_or_default();
        let envelope_chars = String::from_utf8_lossy(&output).chars().count();
        assert!(
            envelope_chars <= DELIVERED_TOOL_TEXT_CHARS,
            "{envelope_chars} characters"
        );
        let report = read_json(&execution);
        assert_eq!(report["hasMore"], json!(false), "{report:.300}");
        assert_eq!(report["nextStartChar"], Value::Null, "{report:.300}");
        assert_eq!(
            report["chars"].as_u64().unwrap_or(0) as usize,
            body.chars().count(),
            "the whole document is one page"
        );
        assert_eq!(report["text"].as_str().unwrap_or_default(), body.as_str());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The model imitates the examples it is shown, so an example has to *be* a call this
    /// tool accepts, and there has to be one per allowed `fillCell` target form: the
    /// end-to-end run sent `label` **and** the coordinates three times in a row, which is
    /// what made the whole filling step cost a request each time.
    #[test]
    fn the_fill_cell_examples_are_calls_the_tool_accepts() {
        let description = DocReplace.descriptor().description;
        for example in [FILL_CELL_BY_LABEL_EXAMPLE, FILL_CELL_BY_COORDINATES_EXAMPLE] {
            assert!(
                description.contains(example),
                "the description must show this call as an example: {example}\n{description}"
            );
        }
        let by_label: Value = serde_json::from_str(FILL_CELL_BY_LABEL_EXAMPLE).expect("json");
        let by_coordinates: Value =
            serde_json::from_str(FILL_CELL_BY_COORDINATES_EXAMPLE).expect("json");
        assert_eq!(
            by_label.get("table"),
            None,
            "the label example must not also carry coordinates"
        );
        assert_eq!(
            by_coordinates.get("label"),
            None,
            "the coordinate example must not also carry a label"
        );
        for key in ["row", "column"] {
            assert!(
                by_coordinates.get(key).is_some(),
                "the coordinate example names all three: {by_coordinates}"
            );
        }

        let dir = temp_dir("docfill-examples");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docfill");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        for example in [by_label, by_coordinates] {
            let mut call = example.clone();
            call["path"] = json!(normalized(&path));
            let prepared = DocReplace
                .prepare(&call, &ctx)
                .unwrap_or_else(|error| panic!("{example} must be accepted: {}", error.message));
            assert_eq!(prepared.tool_name, "doc.replace");
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- P0-d1: the figure the report is about -----------------------------------
    //
    // A report that is *about* an experiment has a figure, and no string replacement
    // can produce one: a picture is a DrawingML paragraph, a relationship part and a
    // media part, none of which exist until something writes them. `insertImage`
    // writes all three, and the promise is the same one every other operation makes:
    // only the parts it names may change, and a call it cannot honour writes nothing.

    /// The model composes the call from the schema, so the schema has to say that a
    /// picture is a thing this tool writes, what it needs, and that the format is decided
    /// by the bytes.
    #[test]
    fn the_image_schema_states_what_a_picture_call_needs() {
        let parameters = DocReplace.descriptor().parameters;
        let operations = parameters["properties"]["operation"]["enum"]
            .as_array()
            .expect("the operations are an enum");
        assert!(
            operations.iter().any(|value| value == "insertImage"),
            "insertImage has to be an operation the model can pick: {operations:?}"
        );
        let branches = parameters["allOf"]
            .as_array()
            .expect("per-operation rules live in the schema");
        let image = branches
            .iter()
            .find(|branch| branch["if"]["properties"]["operation"]["const"] == "insertImage")
            .expect("insertImage has a rule of its own");
        let required = image["then"]["required"]
            .as_array()
            .expect("the rule is a required list");
        assert!(
            required.iter().any(|value| value == "anchorText"),
            "{required:?}"
        );
        assert!(
            required.iter().any(|value| value == "imagePath"),
            "{required:?}"
        );

        let image_path = parameters["properties"]["imagePath"]["description"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            image_path.contains("inside the workspace"),
            "the model must know the picture comes from the workspace: {image_path}"
        );
        assert!(
            image_path.contains("bytes")
                && image_path.contains("PNG")
                && image_path.contains("JPEG"),
            "the format is decided by the bytes, and the schema has to say so: {image_path}"
        );
        let width = parameters["properties"]["width"]["description"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            width.contains("96 dpi") && width.contains("aspect ratio"),
            "the size the model names is in pixels and the other edge follows the image: {width}"
        );
        assert_eq!(
            parameters["properties"]["width"]["maximum"],
            json!(DOC_PAGE_IMAGE_MAX_EDGE_PX),
            "the schema has to bound the size before the tool refuses it"
        );
        let alt = parameters["properties"]["alt"]["description"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        assert!(
            alt.contains("alternate text"),
            "alt has to say what it is for: {alt}"
        );
        let description = DocReplace.descriptor().description;
        assert!(
            description.contains("picture"),
            "the tool description must say it can write a picture: {description}"
        );
    }

    /// The end-to-end case: a figure belongs under a caption, the bytes are a real PNG,
    /// and the paragraph it becomes is a paragraph of *this* document — the anchor's
    /// alignment, the picture inline, the media part byte for byte the file that was
    /// handed in.
    #[test]
    fn doc_replace_inserts_an_image_where_the_paragraph_says_the_figure_belongs() {
        let dir = temp_dir("docimage-insert");
        let path = copy_fixture("template.docx", &dir);
        let image = image_fixture("chart.png");
        let image_path = dir.join("chart.png");
        std::fs::write(&image_path, &image).expect("image copy");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let before_entries = zip_entries(&path);
        let before_xml = document_xml(&path);
        assert!(
            !before_entries.contains_key("word/media/image1.png"),
            "the fixture has to have no picture, or the ids this test asserts mean nothing"
        );

        let execution = run_edit(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&image_path),
                "alt": "图 1 & \"对照\""
            }),
            &ctx,
        )
        .expect("prepare the image insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(report["operation"], "insertImage", "{report}");
        assert_eq!(
            report["paragraphsAfter"].as_u64(),
            report["paragraphsBefore"].as_u64().map(|count| count + 1),
            "one paragraph holds the picture: {report}"
        );
        assert_eq!(report["tablesAfter"], report["tablesBefore"], "{report}");
        assert_eq!(
            report["details"]["image"]["mediaPart"],
            json!("word/media/image1.png"),
            "{report}"
        );
        assert_eq!(
            report["details"]["image"]["relationshipId"],
            json!("rId9"),
            "the document already uses rId1-rId8: {report}"
        );
        assert_eq!(report["details"]["image"]["widthPx"], json!(40), "{report}");
        assert_eq!(
            report["details"]["image"]["heightPx"],
            json!(24),
            "{report}"
        );
        assert!(
            execution.summary.contains("image1.png"),
            "the summary has to name the part it wrote: {}",
            execution.summary
        );

        // The paragraph is DrawingML at the size the header says: 40x24 px at 96 dpi is
        // 381000x228600 EMU.
        let after_xml = document_xml(&path);
        assert!(after_xml.contains("<w:drawing>"), "no drawing was written");
        assert!(
            after_xml.contains("r:embed=\"rId9\""),
            "the picture has to point at the relationship that was added"
        );
        assert!(
            after_xml.contains("<wp:extent cx=\"381000\" cy=\"228600\"/>"),
            "the extent has to be the image's own size"
        );
        assert!(
            after_xml.contains("descr=\"图 1 &amp; &quot;对照&quot;\""),
            "the alt text has to reach the drawing, escaped"
        );
        assert!(
            after_xml.contains("<wp:docPr id=\"1\""),
            "the drawing needs an id of its own"
        );
        // The anchor is centred, and a figure under a centred caption is centred: the
        // paragraph keeps the alignment of the paragraph it was inserted after.
        let drawing_at = after_xml.find("<w:drawing>").expect("drawing");
        let paragraph_start = after_xml[..drawing_at]
            .rfind("<w:p>")
            .expect("the drawing sits in a paragraph");
        assert!(
            after_xml[paragraph_start..drawing_at].contains("<w:jc w:val=\"center\"/>"),
            "the inserted paragraph lost the anchor's alignment"
        );

        // Nothing else in the body moved: document.xml is the old one plus one
        // contiguous insertion.
        let (prefix, suffix) = shared_edges(&before_xml, &after_xml);
        assert_eq!(
            prefix + suffix,
            before_xml.len(),
            "only an insertion may change document.xml"
        );

        // The three parts an image needs, and nothing else.
        let rels = String::from_utf8(zip_entries(&path)["word/_rels/document.xml.rels"].0.clone())
            .expect("rels are utf-8");
        assert!(
            rels.contains(
                "<Relationship Id=\"rId9\" \
                 Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/image\" \
                 Target=\"media/image1.png\"/>"
            ),
            "{rels}"
        );
        let content_types = String::from_utf8(zip_entries(&path)["[Content_Types].xml"].0.clone())
            .expect("content types are utf-8");
        assert!(
            content_types.contains("<Default Extension=\"png\" ContentType=\"image/png\"/>"),
            "a png part without a content type is a package Word will not open: {content_types}"
        );
        let after_entries = zip_entries(&path);
        assert_eq!(
            after_entries["word/media/image1.png"].0, image,
            "the media part has to be the file that was handed in, byte for byte"
        );
        assert_package_delta(
            &before_entries,
            &after_entries,
            &[
                "word/document.xml",
                "word/_rels/document.xml.rels",
                "[Content_Types].xml",
            ],
            &["word/media/image1.png"],
        );

        // And the document still reads as a document: the picture's own paragraph is
        // empty, the caption and the body around it are where they were.
        let after_text = text_of(&path, &ctx);
        assert!(
            after_text.contains("居中说明：\n\n重复标记"),
            "the picture sits between the caption and the next paragraph: {after_text:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Two pictures in one document. `report.docx` already has one of its own
    /// (`image1.png`, `rId9`, drawing id 1), so this is the case that matters: the
    /// second insert must not reuse an id, a media name or a drawing number.
    #[test]
    fn doc_replace_inserting_a_second_image_keeps_every_id_the_document_uses() {
        let dir = temp_dir("docimage-twice");
        let path = copy_fixture("report.docx", &dir);
        let image = image_fixture("chart.png");
        let image_path = dir.join("chart.png");
        std::fs::write(&image_path, &image).expect("image copy");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let content_types_before = zip_entries(&path)["[Content_Types].xml"].0.clone();

        for (expected_media, expected_relationship, expected_drawing) in [
            ("word/media/image2.png", "rId10", 2u64),
            ("word/media/image3.png", "rId11", 3u64),
        ] {
            let execution = run_edit(
                &path,
                json!({
                    "operation": "insertImage",
                    "anchorText": "图示：",
                    "imagePath": normalized(&image_path)
                }),
                &ctx,
            )
            .expect("prepare the second image insert");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "{}",
                execution.summary
            );
            let report = read_json(&execution);
            assert_eq!(
                report["details"]["image"]["mediaPart"],
                json!(expected_media),
                "{report}"
            );
            assert_eq!(
                report["details"]["image"]["relationshipId"],
                json!(expected_relationship),
                "{report}"
            );
            assert_eq!(
                report["details"]["image"]["drawingId"],
                json!(expected_drawing),
                "the drawing id has to be one the document does not use: {report}"
            );
            assert_eq!(
                zip_entries(&path)[expected_media].0,
                image,
                "{expected_media} has to be the image, byte for byte"
            );
        }

        let after_xml = document_xml(&path);
        let mut relationships: Vec<&str> = after_xml
            .match_indices("r:embed=\"")
            .map(|(at, _)| &after_xml[at + 9..at + 9 + after_xml[at + 9..].find('"').unwrap_or(0)])
            .collect();
        relationships.sort();
        assert_eq!(
            relationships,
            vec!["rId10", "rId11", "rId9"],
            "every picture points at its own relationship"
        );
        let mut drawings: Vec<u64> = after_xml
            .match_indices("<wp:docPr id=\"")
            .map(|(at, _)| {
                let rest = &after_xml[at + 14..];
                rest[..rest.find('"').unwrap_or(0)]
                    .parse::<u64>()
                    .expect("a numeric drawing id")
            })
            .collect();
        drawings.sort_unstable();
        assert_eq!(
            drawings,
            vec![1, 2, 3],
            "the drawing ids the document already used must not be reused"
        );

        // The package already declares png, so the content types part must not have
        // been touched at all — not even re-serialised.
        let after = zip_entries(&path);
        assert_eq!(
            after["[Content_Types].xml"].0, content_types_before,
            "a content type that is already declared is not rewritten"
        );
        let before_entries = {
            let mut entries = after.clone();
            entries.remove("word/media/image2.png");
            entries.remove("word/media/image3.png");
            entries
        };
        assert_package_delta(
            &before_entries,
            &after,
            &["word/document.xml", "word/_rels/document.xml.rels"],
            &["word/media/image2.png", "word/media/image3.png"],
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// "real PNG or JPEG" is a claim about bytes, so a `.png` that holds text, a PNG
    /// that was cut in half, and a path that is not there are all refused — before
    /// anything is written.
    #[test]
    fn doc_replace_refuses_bytes_that_are_not_a_real_image_and_writes_nothing() {
        let dir = temp_dir("docimage-bad");
        let path = copy_fixture("template.docx", &dir);
        let image = image_fixture("chart.png");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        let named_png = dir.join("not-really.png");
        std::fs::write(&named_png, b"PNG is written above, the bytes are below\n")
            .expect("fake image");
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&named_png)
            }),
            &ctx,
            "PNG",
        );

        let truncated = dir.join("half.png");
        std::fs::write(&truncated, &image[..image.len() / 2]).expect("truncated image");
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&truncated)
            }),
            &ctx,
            "truncated",
        );

        let empty = dir.join("empty.png");
        std::fs::write(&empty, b"").expect("empty image");
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&empty)
            }),
            &ctx,
            "0 byte",
        );

        let missing = dir.join("nothing-here.png");
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&missing)
            }),
            &ctx,
            "could not be read",
        );

        // A JPEG's magic bytes with a PNG ending: neither format, so neither is guessed.
        let mut frankenstein = image_fixture("photo.jpg");
        frankenstein.extend_from_slice(&image[image.len() - 12..]);
        let mixed = dir.join("mixed.png");
        std::fs::write(&mixed, &frankenstein).expect("mixed image");
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&mixed)
            }),
            &ctx,
            "truncated",
        );

        // The input itself: nothing where a path should be, a directory instead of a
        // file, and a size that is not a whole number of pixels.
        for (arguments, expected) in [
            (
                json!({
                    "operation": "insertImage",
                    "anchorText": "居中说明：",
                    "imagePath": ""
                }),
                "imagePath",
            ),
            (
                json!({
                    "operation": "insertImage",
                    "anchorText": "居中说明：",
                    "imagePath": normalized(&dir)
                }),
                "could not be read",
            ),
            (
                json!({
                    "operation": "insertImage",
                    "anchorText": "居中说明：",
                    "imagePath": normalized(&dir.join("chart.png")),
                    "width": 1.5
                }),
                "width",
            ),
        ] {
            assert_refused_without_writing(&path, arguments, &ctx, expected);
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A picture needs two parts that a text edit never touches, so a package that cannot
    /// hold them is refused rather than written with a broken reference in it. The
    /// fixture here is the minimal package the older tests build: a document part and a
    /// stub content types part, with no relationships at all.
    #[test]
    fn doc_replace_refuses_an_image_the_package_cannot_hold() {
        let dir = temp_dir("docimage-nopackage");
        let image_path = dir.join("chart.png");
        std::fs::write(&image_path, image_fixture("chart.png")).expect("image copy");
        let ctx = context(&dir, "operation:docimage");

        let no_relationships = dir.join("bare.docx");
        write_paragraph_docx(&no_relationships, &["正文"]);
        assert_eq!(
            run_read(&no_relationships, &ctx).outcome,
            Outcome::Succeeded
        );
        assert_refused_without_writing(
            &no_relationships,
            json!({
                "operation": "insertImage",
                "anchorText": "正文",
                "imagePath": normalized(&image_path)
            }),
            &ctx,
            "word/_rels/document.xml.rels",
        );

        // Relationships but no `</Types>`: the media part could not be declared, and an
        // undeclared part is a package Word offers to repair.
        let no_content_types = dir.join("no-types.docx");
        let document = "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
             <w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\">\
             <w:body><w:p><w:r><w:t>正文</w:t></w:r></w:p></w:body></w:document>";
        write_package(
            &no_content_types,
            &[
                ("[Content_Types].xml", b"<Types/>"),
                ("word/document.xml", document.as_bytes()),
                (
                    "word/_rels/document.xml.rels",
                    b"<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\"></Relationships>",
                ),
            ],
        );
        assert_eq!(
            run_read(&no_content_types, &ctx).outcome,
            Outcome::Succeeded
        );
        assert_refused_without_writing(
            &no_content_types,
            json!({
                "operation": "insertImage",
                "anchorText": "正文",
                "imagePath": normalized(&image_path)
            }),
            &ctx,
            "</Types>",
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The image is an input, but it is still a file the tool reads, so it obeys the
    /// same fence as every other target: a picture outside the workspace is refused,
    /// and the document is untouched.
    #[test]
    fn doc_replace_refuses_an_image_that_is_outside_the_workspace() {
        let dir = temp_dir("docimage-outside");
        let path = copy_fixture("template.docx", &dir);
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        let outside = std::env::temp_dir().join(format!(
            "pet-tools-image-outside-{}-{}.png",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::write(&outside, image_fixture("chart.png")).expect("outside image");
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&outside)
            }),
            &ctx,
            "outside the workspace",
        );
        let _ = std::fs::remove_file(&outside);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The anchor rules are the ones `insertParagraphs` already imposes, plus one this
    /// operation needs on its own: a picture inserted into a table cell would change
    /// the cell's content without changing the paragraph count the structural check
    /// accounts for, so a cell is not an anchor.
    #[test]
    fn doc_replace_refuses_an_image_anchor_that_is_not_a_unique_body_paragraph() {
        let dir = temp_dir("docimage-anchor");
        let path = copy_fixture("template.docx", &dir);
        let image_path = dir.join("chart.png");
        std::fs::write(&image_path, image_fixture("chart.png")).expect("image copy");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "这里没有这一段",
                "imagePath": normalized(&image_path)
            }),
            &ctx,
            "no paragraph is exactly",
        );
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "重复标记",
                "imagePath": normalized(&image_path)
            }),
            &ctx,
            "2 paragraphs are exactly",
        );
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "学生姓名：",
                "imagePath": normalized(&image_path)
            }),
            &ctx,
            "table cell",
        );
        // The other half of the same rule: an argument the operation does not take, and
        // a missing one, are refused instead of silently ignored.
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": normalized(&image_path),
                "width": 0
            }),
            &ctx,
            "width",
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The size is taken from the image header when the caller does not give one, is
    /// derived from the header when only one edge is given, and is refused when it is
    /// not a size a page can hold.
    #[test]
    fn doc_replace_sizes_an_image_from_its_header_and_refuses_absurd_sizes() {
        let dir = temp_dir("docimage-size");
        let path = copy_fixture("template.docx", &dir);
        let chart = dir.join("chart.png");
        std::fs::write(&chart, image_fixture("chart.png")).expect("image copy");
        let wide = dir.join("wide.png");
        std::fs::write(&wide, image_fixture("wide.png")).expect("image copy");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        // Only the width: the height follows the image's own aspect ratio (40x24).
        let execution = run_edit(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "结尾段落",
                "imagePath": normalized(&chart),
                "width": 100
            }),
            &ctx,
        )
        .expect("prepare the sized insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["details"]["image"]["widthPx"],
            json!(100),
            "{report}"
        );
        assert_eq!(
            report["details"]["image"]["heightPx"],
            json!(60),
            "100 px wide at 40x24 has to be 60 px tall: {report}"
        );
        assert!(
            document_xml(&path).contains("<wp:extent cx=\"952500\" cy=\"571500\"/>"),
            "the extent has to be the size the caller asked for"
        );

        // A picture wider than the text column is fitted into it, not left running off
        // the page: 1200x300 becomes 600x150, and the shape is preserved.
        let execution = run_edit(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "报告完毕",
                "imagePath": normalized(&wide)
            }),
            &ctx,
        )
        .expect("prepare the wide insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["details"]["image"]["widthPx"],
            json!(600),
            "{report}"
        );
        assert_eq!(
            report["details"]["image"]["heightPx"],
            json!(150),
            "{report}"
        );
        assert!(
            document_xml(&path).contains("<wp:extent cx=\"5715000\" cy=\"1428750\"/>"),
            "a wide image is fitted to the column"
        );

        // A tall picture is fitted by its height instead: 200x1600 becomes 100x800, so it
        // stays on one page without being squashed.
        let tall = dir.join("tall.png");
        std::fs::write(&tall, image_fixture("tall.png")).expect("image copy");
        let execution = run_edit(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "报告完毕",
                "imagePath": normalized(&tall)
            }),
            &ctx,
        )
        .expect("prepare the tall insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["details"]["image"]["widthPx"],
            json!(100),
            "{report}"
        );
        assert_eq!(
            report["details"]["image"]["heightPx"],
            json!(800),
            "{report}"
        );
        assert!(
            document_xml(&path).contains("<wp:extent cx=\"952500\" cy=\"7620000\"/>"),
            "a tall image is fitted to the page's height"
        );

        for width in [0u64, DOC_PAGE_IMAGE_MAX_EDGE_PX + 1, 100_000] {
            assert_refused_without_writing(
                &path,
                json!({
                    "operation": "insertImage",
                    "anchorText": "结尾段落",
                    "imagePath": normalized(&chart),
                    "width": width
                }),
                &ctx,
                "width",
            );
        }
        assert_refused_without_writing(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "结尾段落",
                "imagePath": normalized(&chart),
                "height": 5_000
            }),
            &ctx,
            "height",
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The format comes from the bytes, not the file name: a JPEG named `.png` is a
    /// JPEG, and the part it becomes says so. Handing the same file into a document
    /// that already declares `jpeg` must leave the content types untouched.
    #[test]
    fn doc_replace_takes_the_image_format_from_the_bytes_and_not_the_name() {
        let dir = temp_dir("docimage-jpeg");
        let path = copy_fixture("report.docx", &dir);
        let named_wrong = dir.join("photo-named.png");
        let image = image_fixture("photo.jpg");
        std::fs::write(&named_wrong, &image).expect("image copy");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);
        let content_types_before = zip_entries(&path)["[Content_Types].xml"].0.clone();

        let execution = run_edit(
            &path,
            json!({
                "operation": "insertImage",
                "anchorText": "图示：",
                "imagePath": normalized(&named_wrong)
            }),
            &ctx,
        )
        .expect("prepare the jpeg insert");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let report = read_json(&execution);
        assert_eq!(
            report["details"]["image"]["contentType"],
            json!("image/jpeg"),
            "{report}"
        );
        assert_eq!(
            report["details"]["image"]["mediaPart"],
            json!("word/media/image2.jpeg"),
            "{report}"
        );
        assert_eq!(report["details"]["image"]["widthPx"], json!(32), "{report}");
        assert_eq!(
            report["details"]["image"]["heightPx"],
            json!(16),
            "the JPEG's own frame size comes from its SOF marker: {report}"
        );
        let after = zip_entries(&path);
        assert_eq!(after["word/media/image2.jpeg"].0, image);
        assert_eq!(
            after["[Content_Types].xml"].0, content_types_before,
            "image/jpeg is already declared, so the part must not be rewritten"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The independent read: python-docx opens the package the tool wrote, resolves
    /// every picture's relationship to a media part and hands back the image bytes. A
    /// unit test that reads the zip back with the crate that wrote it only proves the
    /// writer agrees with itself.
    #[test]
    fn the_inserted_image_package_opens_in_an_independent_reader() {
        let Some(python) = python_with_docx() else {
            eprintln!(
                "skipped: no interpreter with python-docx on this machine (set PET_PYTHON); \
                 the package was NOT read by an independent implementation"
            );
            return;
        };
        let dir = temp_dir("docimage-independent");
        let path = copy_fixture("report.docx", &dir);
        let chart = image_fixture("chart.png");
        let photo = image_fixture("photo.jpg");
        let chart_path = dir.join("chart.png");
        let photo_path = dir.join("photo.jpg");
        std::fs::write(&chart_path, &chart).expect("image copy");
        std::fs::write(&photo_path, &photo).expect("image copy");
        let ctx = context(&dir, "operation:docimage");
        assert_eq!(run_read(&path, &ctx).outcome, Outcome::Succeeded);

        for image_path in [&chart_path, &photo_path] {
            let execution = run_edit(
                &path,
                json!({
                    "operation": "insertImage",
                    "anchorText": "图示：",
                    "imagePath": normalized(image_path)
                }),
                &ctx,
            )
            .expect("prepare the insert");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "{}",
                execution.summary
            );
        }

        let report = independent_image_report(&python, &path);
        assert_eq!(report["opened"], json!(true), "{report}");
        assert_eq!(
            report["inlineShapes"],
            json!(3),
            "the fixture's own picture plus the two that were inserted: {report}"
        );
        assert_eq!(report["problems"], json!([]), "{report}");
        let images = report["images"].as_array().expect("images");
        assert_eq!(images.len(), 3, "{report}");
        let mut partnames: Vec<&str> = images
            .iter()
            .map(|image| image["partname"].as_str().unwrap_or_default())
            .collect();
        partnames.sort();
        assert_eq!(
            partnames,
            vec![
                "/word/media/image1.png",
                "/word/media/image2.png",
                "/word/media/image3.jpeg"
            ],
            "{report}"
        );
        let mut digests: Vec<&str> = images
            .iter()
            .map(|image| image["sha256"].as_str().unwrap_or_default())
            .collect();
        digests.sort();
        let mut expected = vec![
            pet_kernel::canonical::sha256_digest(&chart)
                .trim_start_matches("sha256:")
                .to_string(),
            pet_kernel::canonical::sha256_digest(&photo)
                .trim_start_matches("sha256:")
                .to_string(),
        ];
        expected.sort();
        for digest in &expected {
            assert!(
                digests.contains(&digest.as_str()),
                "the reader must hand back exactly the bytes that were inserted: {digest} \
                 missing from {digests:?}"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -- the pictures a package embeds, as the artifacts checker reads them ------

    /// A package with exactly the parts a test names, so a package that *looks* fine and
    /// embeds a picture it cannot produce can be written on purpose.
    fn write_package(path: &Path, parts: &[(&str, &[u8])]) {
        use std::io::Write;
        let file = std::fs::File::create(path).expect("create package");
        let mut writer = zip::ZipWriter::new(file);
        let options = zip::write::SimpleFileOptions::default();
        for (name, bytes) in parts {
            writer.start_file(*name, options).expect("start part");
            writer.write_all(bytes).expect("write part");
        }
        writer.finish().expect("finish package");
    }

    const PICTURE_BODY: &str = "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
        <w:document xmlns:w=\"http://schemas.openxmlformats.org/wordprocessingml/2006/main\" \
        xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\" \
        xmlns:r=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships\">\
        <w:body><w:p><w:r><w:t>图示：</w:t></w:r></w:p>\
        <w:p><w:r><w:drawing><wp:inline \
        xmlns:wp=\"http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing\">\
        <a:blip r:embed=\"rId7\"/></wp:inline></w:drawing></w:r></w:p></w:body></w:document>";

    /// The relationship a picture is attached through, as the package writes it.
    fn picture_relationships(target: &str) -> String {
        format!(
            "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
             <Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">\
             <Relationship Id=\"rId7\" \
             Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/image\" \
             Target=\"{target}\"/></Relationships>"
        )
    }

    const CONTENT_TYPES: &str = "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
        <Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">\
        <Default Extension=\"png\" ContentType=\"image/png\"/>\
        <Default Extension=\"rels\" \
        ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/>\
        <Default Extension=\"xml\" ContentType=\"application/xml\"/></Types>";

    #[test]
    fn docx_images_names_the_media_part_each_picture_resolves_to() {
        let report = image_fixture("report.docx");
        let images = docx_images(&report).expect("the fixture's picture resolves");
        assert_eq!(images.references, 1);
        assert_eq!(images.media_parts, vec!["word/media/image1.png"]);

        let template = image_fixture("template.docx");
        let images = docx_images(&template).expect("a document with no picture is fine");
        assert_eq!(images.references, 0);
        assert!(images.media_parts.is_empty());
    }

    #[test]
    fn docx_images_refuses_a_picture_the_package_cannot_produce() {
        let dir = temp_dir("docimages-broken");
        // The body embeds an id the relationships part does not declare.
        let missing_relationship = dir.join("missing-relationship.docx");
        write_package(
            &missing_relationship,
            &[
                ("[Content_Types].xml", CONTENT_TYPES.as_bytes()),
                (
                    "word/document.xml",
                    PICTURE_BODY.replace("rId7", "rId99").as_bytes(),
                ),
                (
                    "word/_rels/document.xml.rels",
                    picture_relationships("media/figure.png").as_bytes(),
                ),
                ("word/media/figure.png", b"not read by this check"),
            ],
        );
        let error = docx_images(&std::fs::read(&missing_relationship).expect("bytes"))
            .expect_err("a picture with no relationship must not resolve");
        assert!(error.contains("rId99"), "{error}");
        assert!(error.contains("does not declare"), "{error}");

        let missing_part = dir.join("missing-part.docx");
        write_package(
            &missing_part,
            &[
                ("[Content_Types].xml", CONTENT_TYPES.as_bytes()),
                ("word/document.xml", PICTURE_BODY.as_bytes()),
                (
                    "word/_rels/document.xml.rels",
                    picture_relationships("media/figure.png").as_bytes(),
                ),
            ],
        );
        let error = docx_images(&std::fs::read(&missing_part).expect("bytes"))
            .expect_err("a relationship pointing at nothing must not resolve");
        assert!(error.contains("word/media/figure.png"), "{error}");
        assert!(error.contains("not in the package"), "{error}");

        let empty_part = dir.join("empty-part.docx");
        write_package(
            &empty_part,
            &[
                ("[Content_Types].xml", CONTENT_TYPES.as_bytes()),
                ("word/document.xml", PICTURE_BODY.as_bytes()),
                (
                    "word/_rels/document.xml.rels",
                    picture_relationships("media/figure.png").as_bytes(),
                ),
                ("word/media/figure.png", b""),
            ],
        );
        let error = docx_images(&std::fs::read(&empty_part).expect("bytes"))
            .expect_err("an empty media part is not a picture");
        assert!(error.contains("empty"), "{error}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A linked picture is a real reference and not a part of this package: the check has
    /// to count it and must not demand a media part that the package was never asked to
    /// hold.
    #[test]
    fn docx_images_counts_a_linked_picture_without_demanding_a_part() {
        let dir = temp_dir("docimages-link");
        let path = dir.join("linked.docx");
        write_package(
            &path,
            &[
                ("[Content_Types].xml", CONTENT_TYPES.as_bytes()),
                ("word/document.xml", PICTURE_BODY.as_bytes()),
                (
                    "word/_rels/document.xml.rels",
                    "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\
                     <Relationships \
                     xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">\
                     <Relationship Id=\"rId7\" \
                     Type=\"http://schemas.openxmlformats.org/officeDocument/2006/relationships/image\" \
                     Target=\"https://example.invalid/figure.png\" TargetMode=\"External\"/>\
                     </Relationships>"
                        .as_bytes(),
                ),
            ],
        );
        let images = docx_images(&std::fs::read(&path).expect("bytes")).expect("a link resolves");
        assert_eq!(images.references, 1);
        assert!(images.media_parts.is_empty(), "{images:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
