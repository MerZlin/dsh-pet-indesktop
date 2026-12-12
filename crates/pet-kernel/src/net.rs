//! Where a network target points, judged by its **address**, never by its text.
//!
//! The rule this module exists for is `HG-NET-PRIVATE` (`contracts/permission.md` §2): the
//! guard asks when a target **resolves to** loopback / private / link-local / metadata
//! space. Measuring the guard on a real unattended turn showed what happens when "resolves
//! to" is implemented as "the URL contains": `web.fetch` of
//! `https://www.rfc-editor.org/rfc/rfc9110.txt` was denied as a private target because the
//! document's own name contains `9110.` — and `10.` is a needle in the old list
//! (`evidence/45/H0-D-REAL-MM-RESEARCH` §7 P1). Every public address whose URL happened to
//! contain `10.`, `192.168.` or `172.16.` was unfetchable in a turn nobody was watching,
//! and the 127/8 block was only ever matched at its first address (`127.0.0.1`), so
//! `127.1.2.3` — the same loopback network — was not recognized at all.
//!
//! Two facts make this one function instead of two implementations: the permission layer
//! asks the question before a call runs, and the HTTP client asks it again for every
//! redirect hop and for the addresses a name resolves to (`crates/pet-tools/src/web.rs`).
//! Both read the tables below, so they cannot disagree about what "private" means.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

/// One http(s) address, split into the parts a policy decision needs.
///
/// Deliberately small: the only fields the rules need are the scheme, the host, the port it
/// would dial and the path. Percent-decoding, IDNA and query semantics are not decided here
/// — a caller that needs a full URL parser has one; this is the part that answers "where
/// does this point".
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NetUrl {
    /// The address as the caller wrote it, trimmed.
    pub raw: String,
    /// `http` or `https`, lowercased.
    pub scheme: String,
    /// The host, lowercased, with the brackets of an IPv6 literal removed.
    pub host: String,
    /// The port that would be dialled: explicit when the address names one, otherwise the
    /// scheme's default.
    pub port: u16,
    /// The path, starting with `/`, without the query or fragment.
    pub path: String,
}

/// Why an address could not be read as an http(s) URL.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum NetUrlError {
    Empty,
    NoScheme,
    UnsupportedScheme(String),
    NoHost,
    BadPort(String),
}

impl std::fmt::Display for NetUrlError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            NetUrlError::Empty => write!(formatter, "the address is empty"),
            NetUrlError::NoScheme => write!(formatter, "it is not an absolute URL"),
            NetUrlError::UnsupportedScheme(scheme) => {
                write!(formatter, "the {scheme}: scheme is not http(s)")
            }
            NetUrlError::NoHost => write!(formatter, "it has no host"),
            NetUrlError::BadPort(port) => write!(formatter, "the port {port:?} is not a number"),
        }
    }
}

impl NetUrl {
    /// Reads an absolute http(s) URL into its parts.
    ///
    /// A non-http(s) scheme is an error rather than a guess: this module answers questions
    /// about http(s) targets, and pretending a `file:` or `data:` address has a host would
    /// invent a verdict. Credentials in the authority are dropped from the host (they are a
    /// separate question, one the tools refuse outright) so a password can never change the
    /// answer to "is this private".
    pub fn parse(raw: &str) -> Result<NetUrl, NetUrlError> {
        let text = raw.trim();
        if text.is_empty() {
            return Err(NetUrlError::Empty);
        }
        let (scheme, rest) = text.split_once("://").ok_or(NetUrlError::NoScheme)?;
        let scheme = scheme.to_ascii_lowercase();
        if scheme != "http" && scheme != "https" {
            return Err(NetUrlError::UnsupportedScheme(scheme));
        }
        let (authority, tail) = match rest.find(['/', '?', '#']) {
            Some(index) => (&rest[..index], &rest[index..]),
            None => (rest, ""),
        };
        let authority = match authority.rsplit_once('@') {
            Some((_userinfo, host)) => host,
            None => authority,
        };
        if authority.is_empty() {
            return Err(NetUrlError::NoHost);
        }
        let (host, port_text) = split_host_port(authority)?;
        if host.is_empty() {
            return Err(NetUrlError::NoHost);
        }
        let default_port = if scheme == "https" { 443 } else { 80 };
        let port = match port_text {
            Some(text) => text
                .parse::<u16>()
                .map_err(|_| NetUrlError::BadPort(text.to_string()))?,
            None => default_port,
        };
        let path = match tail.find(['?', '#']) {
            Some(index) => &tail[..index],
            None => tail,
        };
        Ok(NetUrl {
            raw: text.to_string(),
            scheme,
            host: host.to_ascii_lowercase(),
            port,
            path: if path.is_empty() {
                "/".to_string()
            } else {
                path.to_string()
            },
        })
    }

    /// `scheme://host:port` — the identity a redirect may not wander away from.
    pub fn origin(&self) -> String {
        format!("{}://{}:{}", self.scheme, self.host, self.port)
    }

    /// Whether the host is written as an address rather than a name.
    pub fn host_literal(&self) -> Option<IpAddr> {
        parse_literal(&self.host)
    }
}

/// Splits `host[:port]`, keeping an IPv6 literal in brackets together.
fn split_host_port(authority: &str) -> Result<(&str, Option<&str>), NetUrlError> {
    if let Some(rest) = authority.strip_prefix('[') {
        let end = rest.find(']').ok_or(NetUrlError::NoHost)?;
        let host = &rest[..end];
        let after = &rest[end + 1..];
        let port = match after.strip_prefix(':') {
            Some(text) => Some(text),
            None if after.is_empty() => None,
            None => return Err(NetUrlError::NoHost),
        };
        return Ok((host, port));
    }
    match authority.rsplit_once(':') {
        // A bare IPv6 literal without brackets has more than one colon and cannot be split
        // into host and port; the whole text is the host (it will not parse as an address
        // either, which is the honest answer for a malformed target).
        Some((host, port)) if !host.contains(':') => Ok((host, Some(port))),
        _ => Ok((authority, None)),
    }
}

fn parse_literal(host: &str) -> Option<IpAddr> {
    let literal = host.split('%').next().unwrap_or(host);
    if let Ok(v4) = literal.parse::<Ipv4Addr>() {
        return Some(IpAddr::V4(v4));
    }
    if let Ok(v6) = literal.parse::<Ipv6Addr>() {
        return Some(IpAddr::V6(v6));
    }
    None
}

/// Why an address is this machine or its local network, or `None` when it is public.
///
/// One table for both layers (see the module docs). The whole families are covered, not
/// their first member: 127/8 is loopback, not just 127.0.0.1.
pub fn private_address_reason(addr: IpAddr) -> Option<&'static str> {
    match addr {
        IpAddr::V4(v4) => private_v4_reason(v4),
        IpAddr::V6(v6) => {
            // `::ffff:127.0.0.1` is the same address as `127.0.0.1`, and a URL may carry
            // either spelling, so the mapped form is judged by the address it maps to.
            if let Some(v4) = v6.to_ipv4_mapped() {
                return private_v4_reason(v4);
            }
            if v6.is_loopback() {
                return Some("it is a loopback address");
            }
            if v6.is_unspecified() {
                return Some("it is the unspecified address");
            }
            let segments = v6.segments();
            if (segments[0] & 0xfe00) == 0xfc00 {
                return Some("it is a private IPv6 (unique local) address");
            }
            if (segments[0] & 0xffc0) == 0xfe80 {
                return Some("it is a link-local IPv6 address");
            }
            None
        }
    }
}

fn private_v4_reason(ip: Ipv4Addr) -> Option<&'static str> {
    if ip.is_loopback() {
        return Some("it is a loopback address");
    }
    if ip.is_private() {
        return Some("it is a private-network address");
    }
    if ip.is_link_local() {
        return Some("it is a link-local address (cloud metadata lives there)");
    }
    if ip.is_unspecified() {
        return Some("it is the unspecified address");
    }
    if ip.is_broadcast() {
        return Some("it is the broadcast address");
    }
    None
}

/// Why a *name or address literal* points at this machine or its local network.
///
/// Only literals and local names are judged here. What a name **resolves to** is a fact
/// that needs a resolver, so it is judged where a resolver exists: the HTTP client checks
/// the addresses it is about to dial, per hop (`crates/pet-tools/src/web.rs`).
pub fn private_host_reason(host: &str) -> Option<&'static str> {
    let lowered = host
        .trim()
        .trim_matches(['[', ']'])
        // `localhost.` is the same name as `localhost` in DNS: the root label is implicit.
        .trim_end_matches('.')
        .to_ascii_lowercase();
    if lowered.is_empty() {
        return None;
    }
    if lowered == "localhost" || lowered.ends_with(".localhost") {
        return Some("it is the local machine's own name");
    }
    if lowered.ends_with(".local") || lowered.ends_with(".internal") {
        return Some("it is a local-network name");
    }
    if let Some(addr) = parse_literal(&lowered) {
        return private_address_reason(addr);
    }
    None
}

/// One address inside a target string that lands on this machine or its local network.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PrivateTarget {
    /// The address as the target carried it.
    pub raw: String,
    /// Why it counts as private.
    pub reason: &'static str,
}

/// Every private address a normalized target carries.
///
/// A target string is not always one address: `web.fetch` accepts up to four sources in one
/// call and normalizes them into one space-separated target, and `web.search` appends its
/// query to the declared endpoint. Judging the *string* is what produced the defect; judging
/// each address it names is what the rule asks for.
///
/// A token that is not an address at all (a relative path, a bare word) yields nothing: the
/// tool that prepares the call refuses it, and inventing a network verdict from text nobody
/// could parse is how a guard becomes folklore.
pub fn private_targets(text: &str) -> Vec<PrivateTarget> {
    let mut out: Vec<PrivateTarget> = Vec::new();
    for token in text.split_whitespace() {
        let reason = match NetUrl::parse(token) {
            Ok(url) => private_host_reason(&url.host),
            // `host:port` without a scheme, and a bare host: still an address the caller
            // named, so it is judged the same way.
            Err(_) => bare_host_reason(token),
        };
        if let Some(reason) = reason {
            out.push(PrivateTarget {
                raw: token.to_string(),
                reason,
            });
        }
    }
    out
}

fn bare_host_reason(token: &str) -> Option<&'static str> {
    let (host, _port) = split_host_port(token).ok()?;
    let host = host.trim();
    if host.is_empty() {
        return None;
    }
    private_host_reason(host)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn addr(text: &str) -> IpAddr {
        text.parse().expect("address")
    }

    #[test]
    fn the_whole_private_ranges_are_covered_not_their_first_member() {
        for (text, why) in [
            ("127.0.0.1", "loopback"),
            ("127.1.2.3", "loopback"),
            ("127.255.255.254", "loopback"),
            ("10.0.0.5", "private"),
            ("10.255.255.255", "private"),
            ("172.16.0.1", "private"),
            ("172.31.255.255", "private"),
            ("192.168.1.1", "private"),
            ("169.254.169.254", "link-local"),
            ("0.0.0.0", "unspecified"),
            ("::1", "loopback"),
            ("::", "unspecified"),
            ("::ffff:127.0.0.1", "loopback"),
            ("fd00::1", "unique local"),
            ("fe80::1", "link-local"),
        ] {
            let reason = private_address_reason(addr(text))
                .unwrap_or_else(|| panic!("{text} must be private"));
            assert!(
                reason.contains(why),
                "{text}: expected a {why} reason, got {reason}"
            );
        }
    }

    #[test]
    fn public_addresses_stay_public() {
        for text in [
            "8.8.8.8",
            "1.1.1.1",
            "11.0.0.1",
            "9.255.255.255",
            "172.15.255.255",
            "172.32.0.0",
            "192.169.1.1",
            "169.255.0.1",
            "2001:4860:4860::8888",
            "::ffff:8.8.8.8",
        ] {
            assert_eq!(
                private_address_reason(addr(text)),
                None,
                "{text} is a public address"
            );
        }
    }

    #[test]
    fn the_url_is_read_into_host_port_and_path() {
        let url = NetUrl::parse("https://www.rfc-editor.org/rfc/rfc9110.txt").expect("parse");
        assert_eq!(url.scheme, "https");
        assert_eq!(url.host, "www.rfc-editor.org");
        assert_eq!(url.port, 443);
        assert_eq!(url.path, "/rfc/rfc9110.txt");

        let url = NetUrl::parse("HTTP://127.0.0.1:8888/Search?q=10.x#top").expect("parse");
        assert_eq!(url.scheme, "http");
        assert_eq!(url.host, "127.0.0.1");
        assert_eq!(url.port, 8888);
        assert_eq!(url.path, "/Search");
        assert_eq!(url.origin(), "http://127.0.0.1:8888");

        let url = NetUrl::parse("http://[::1]:8080/x").expect("parse");
        assert_eq!(url.host, "::1");
        assert_eq!(url.port, 8080);

        let url = NetUrl::parse("http://user:pw@127.0.0.1/").expect("parse");
        assert_eq!(url.host, "127.0.0.1", "a password is not part of the host");

        assert_eq!(
            NetUrl::parse("file:///c:/windows"),
            Err(NetUrlError::UnsupportedScheme("file".to_string()))
        );
        assert_eq!(NetUrl::parse("example.org/x"), Err(NetUrlError::NoScheme));
        assert_eq!(NetUrl::parse("http://"), Err(NetUrlError::NoHost));
    }

    #[test]
    fn a_name_is_judged_by_what_it_says_not_by_what_it_contains() {
        for host in [
            "localhost",
            "localhost.",
            "api.localhost",
            "printer.local",
            "service.internal",
            "127.0.0.1",
            "10.1.2.3",
            "::1",
        ] {
            assert!(
                private_host_reason(host).is_some(),
                "{host} is this machine or its local network"
            );
        }
        for host in [
            // The defect in one line: these names are public, whatever their spelling.
            "10.example.org",
            "192.168.example.org",
            "172.16.example.org",
            "www.rfc-editor.org",
            "not-local.example.com",
        ] {
            assert_eq!(private_host_reason(host), None, "{host} is a public name");
        }
    }

    #[test]
    fn a_target_string_is_judged_address_by_address() {
        let public = "https://www.rfc-editor.org/rfc/rfc9110.txt";
        assert!(private_targets(public).is_empty(), "9110. is not 10/8");

        let mixed = "https://www.rfc-editor.org/rfc/rfc9110.txt http://127.0.0.1:8080/";
        let found = private_targets(mixed);
        assert_eq!(found.len(), 1, "{found:?}");
        assert_eq!(found[0].raw, "http://127.0.0.1:8080/");

        let bare = private_targets("10.0.0.5:8080");
        assert_eq!(bare.len(), 1, "{bare:?}");

        // Text that is not an address is not a network verdict.
        assert!(private_targets("not-a-url").is_empty());
        assert!(private_targets("notes/10.pdf").is_empty());
        assert!(private_targets("").is_empty());
    }
}
