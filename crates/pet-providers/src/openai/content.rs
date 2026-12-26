use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ContentKind {
    Answer,
    Reasoning,
}

/// Separates gateways' `<thinking>` content from the answer. A missing opening `>` is
/// accepted only before any answer text and only when a real closing tag is present.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct ContentNormalizer {
    buffer: String,
    thinking: bool,
}

impl ContentNormalizer {
    const OPEN: &'static str = "<thinking";
    const CLOSE: &'static str = "</thinking>";

    pub(super) fn push(&mut self, delta: &str, answered: bool) -> Vec<(ContentKind, String)> {
        self.buffer.push_str(delta);
        let mut output = Vec::new();
        loop {
            if self.thinking {
                if let Some(start) = self.buffer.find(Self::CLOSE) {
                    self.emit(&mut output, ContentKind::Reasoning, start);
                    self.buffer.drain(..Self::CLOSE.len());
                    self.thinking = false;
                    continue;
                }
                let retained = retained_prefix(&self.buffer, Self::CLOSE);
                let end = self.buffer.len() - retained;
                self.emit(&mut output, ContentKind::Reasoning, end);
                break;
            }
            if answered {
                self.emit(&mut output, ContentKind::Answer, self.buffer.len());
                break;
            }
            let leading = self.buffer.len() - self.buffer.trim_start().len();
            let rest = &self.buffer[leading..];
            if !rest.starts_with(Self::OPEN) {
                if Self::OPEN.starts_with(rest) {
                    break;
                }
                self.emit(&mut output, ContentKind::Answer, self.buffer.len());
                break;
            }
            let Some(next) = rest[Self::OPEN.len()..].chars().next() else {
                break;
            };
            if next == '>' {
                self.buffer.drain(..leading + Self::OPEN.len() + 1);
                self.thinking = true;
                continue;
            }
            if next.is_ascii_uppercase() {
                if xml_opening_tag_len(rest).is_some() {
                    self.emit(&mut output, ContentKind::Answer, self.buffer.len());
                    break;
                }
                if !rest.contains(Self::CLOSE) {
                    break;
                }
                self.buffer.drain(..leading + Self::OPEN.len());
                self.thinking = true;
                continue;
            }
            self.emit(&mut output, ContentKind::Answer, self.buffer.len());
            break;
        }
        output
    }

    pub(super) fn finish(&mut self) -> Vec<(ContentKind, String)> {
        let kind = if self.thinking {
            ContentKind::Reasoning
        } else {
            ContentKind::Answer
        };
        let mut output = Vec::new();
        self.emit(&mut output, kind, self.buffer.len());
        output
    }

    fn emit(&mut self, output: &mut Vec<(ContentKind, String)>, kind: ContentKind, end: usize) {
        if end == 0 {
            return;
        }
        let text = self.buffer.drain(..end).collect::<String>();
        output.push((kind, text));
    }
}

fn xml_opening_tag_len(text: &str) -> Option<usize> {
    let bytes = text.as_bytes();
    if bytes.first() != Some(&b'<') {
        return None;
    }
    let mut cursor = xml_name_end(text, 1)?;
    let mut attributes = Vec::new();
    loop {
        match *bytes.get(cursor)? {
            b'>' => return Some(cursor + 1),
            b'/' if bytes.get(cursor + 1) == Some(&b'>') => return Some(cursor + 2),
            b'/' => return None,
            byte if byte.is_ascii_whitespace() => {
                cursor = skip_xml_whitespace(bytes, cursor);
                match bytes.get(cursor) {
                    Some(b'>') => return Some(cursor + 1),
                    Some(b'/') if bytes.get(cursor + 1) == Some(&b'>') => {
                        return Some(cursor + 2);
                    }
                    Some(_) => {
                        let (end, name) = xml_attribute_end(text, cursor)?;
                        if attributes.contains(&name) {
                            return None;
                        }
                        attributes.push(name);
                        cursor = end;
                    }
                    None => return None,
                }
            }
            _ => return None,
        }
    }
}

fn xml_name_end(text: &str, start: usize) -> Option<usize> {
    let mut chars = text[start..].char_indices();
    let (_, first) = chars.next()?;
    if !xml_name_start(first) {
        return None;
    }
    let mut end = start + first.len_utf8();
    for (offset, ch) in chars {
        if !xml_name_char(ch) {
            break;
        }
        end = start + offset + ch.len_utf8();
    }
    Some(end)
}

fn xml_name_start(ch: char) -> bool {
    matches!(
        ch,
        ':' | 'A'..='Z' | '_' | 'a'..='z'
            | '\u{c0}'..='\u{d6}' | '\u{d8}'..='\u{f6}' | '\u{f8}'..='\u{2ff}'
            | '\u{370}'..='\u{37d}' | '\u{37f}'..='\u{1fff}'
            | '\u{200c}'..='\u{200d}' | '\u{2070}'..='\u{218f}'
            | '\u{2c00}'..='\u{2fef}' | '\u{3001}'..='\u{d7ff}'
            | '\u{f900}'..='\u{fdcf}' | '\u{fdf0}'..='\u{fffd}'
            | '\u{10000}'..='\u{effff}'
    )
}

fn xml_name_char(ch: char) -> bool {
    xml_name_start(ch)
        || matches!(
            ch,
            '-' | '.' | '0'..='9' | '\u{b7}' | '\u{300}'..='\u{36f}'
                | '\u{203f}'..='\u{2040}'
        )
}

fn xml_attribute_end(text: &str, start: usize) -> Option<(usize, &str)> {
    let bytes = text.as_bytes();
    let name_end = xml_name_end(text, start)?;
    let name = &text[start..name_end];
    let mut cursor = skip_xml_whitespace(bytes, name_end);
    if bytes.get(cursor) != Some(&b'=') {
        return None;
    }
    cursor = skip_xml_whitespace(bytes, cursor + 1);
    let quote = *bytes.get(cursor)?;
    if !matches!(quote, b'\'' | b'"') {
        return None;
    }
    cursor += 1;
    while cursor < text.len() {
        let ch = text[cursor..].chars().next()?;
        match ch {
            '<' => return None,
            '&' => cursor = xml_entity_end(text, cursor)?,
            ch if ch == char::from(quote) => return Some((cursor + 1, name)),
            ch if !xml_char(ch) => return None,
            ch => cursor += ch.len_utf8(),
        }
    }
    None
}

fn xml_entity_end(text: &str, start: usize) -> Option<usize> {
    let tail = &text[start + 1..];
    let semicolon = tail.find(';')?;
    let entity = &tail[..semicolon];
    let valid = if let Some(hex) = entity.strip_prefix("#x") {
        !hex.is_empty()
            && hex.bytes().all(|byte| byte.is_ascii_hexdigit())
            && u32::from_str_radix(hex, 16)
                .ok()
                .and_then(char::from_u32)
                .is_some_and(xml_char)
    } else if let Some(decimal) = entity.strip_prefix('#') {
        !decimal.is_empty()
            && decimal.bytes().all(|byte| byte.is_ascii_digit())
            && decimal
                .parse::<u32>()
                .ok()
                .and_then(char::from_u32)
                .is_some_and(xml_char)
    } else {
        matches!(entity, "amp" | "lt" | "gt" | "apos" | "quot")
    };
    valid.then_some(start + semicolon + 2)
}

fn xml_char(ch: char) -> bool {
    matches!(
        ch,
        '\u{9}' | '\u{a}' | '\u{d}' | '\u{20}'..='\u{d7ff}'
            | '\u{e000}'..='\u{fffd}' | '\u{10000}'..='\u{10ffff}'
    )
}

fn skip_xml_whitespace(bytes: &[u8], mut cursor: usize) -> usize {
    while bytes
        .get(cursor)
        .is_some_and(|byte| matches!(byte, b' ' | b'\t' | b'\r' | b'\n'))
    {
        cursor += 1;
    }
    cursor
}

fn retained_prefix(text: &str, marker: &str) -> usize {
    let maximum = marker.len().saturating_sub(1).min(text.len());
    (1..=maximum)
        .rev()
        .find(|length| {
            marker
                .as_bytes()
                .starts_with(&text.as_bytes()[text.len() - length..])
        })
        .unwrap_or(0)
}
