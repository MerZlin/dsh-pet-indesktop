//! Which listed model an id is: a source-level port of Dim's `match_models`,
//! `canonical`, `variants`, `numbers` and `similarity`
//! (`crates/dim-app-server/src/model_catalog.rs`), MIT, Copyright (c) 2026
//! arcships; see `NOTICE`.
//!
//! A product config names a model one way and an endpoint's `GET /models` names
//! it another (`DeepSeek-V4-Pro`, `deepseek_v4_pro`, `models/deepseek-v4-pro`,
//! `vendor/deepseek-v4-pro`). Dim's order, kept here unchanged, is what decides
//! whether that is the same model:
//!
//! 1. **exact** — the listing spells the id as configured;
//! 2. **spelling variant** — exactly one entry has the same canonical id (case,
//!    `_`/`:`/whitespace and a `models/` prefix normalised away, and a
//!    `vendor/` path compared by its tail);
//! 3. **near miss** — one entry answers the same version numbers and clears both
//!    of Dim's thresholds: similarity ≥ [`FUZZY_MINIMUM_SIMILARITY`] *and* a lead
//!    of ≥ [`FUZZY_MINIMUM_LEAD`] over the runner-up.
//!
//! Everything else is [`UnmatchedModelId`]: two entries that spell one id alike,
//! a near miss under either threshold, or a listing whose version numbers do not
//! line up at all. A listing that offers one plausible-looking model is not a
//! licence to pick it — a wrong window is worse than a refused run, because the
//! refusal names every id the endpoint does list and the operator can act.
//!
//! Matching never aliases an id: resemblance is not a rename. The one mapping
//! this product can vouch for — its own former default, which the endpoint now
//! lists under another id — is declared in [`crate::limits`] and adopted there
//! only when the listing carries that id and states a window
//! ([`MatchKind::Alias`]).

use std::collections::HashSet;

/// The similarity a near miss must reach (Dim's `match_models`).
pub const FUZZY_MINIMUM_SIMILARITY: f64 = 0.82;

/// How far a near miss must lead the runner-up, so a pick is not a coin toss
/// (Dim's `match_models`).
pub const FUZZY_MINIMUM_LEAD: f64 = 0.08;

/// How a listed entry was identified as the configured model.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum MatchKind {
    /// The listing spells the id exactly as the caller configured it.
    Exact,
    /// One entry has the same canonical id; only its spelling differs.
    Normalized,
    /// One entry answers the same version numbers and cleared both thresholds.
    Fuzzy { similarity: f64, lead: f64 },
    /// The configured id is a former default of this product that the endpoint
    /// lists under another id, and the listing declares that entry.
    ///
    /// [`match_model_id`] never answers this: resemblance is not a rename. The
    /// alias itself lives with the product facts it comes from, in
    /// [`crate::limits`], which only adopts it when the listing carries the
    /// target and states a window.
    Alias,
}

impl std::fmt::Display for MatchKind {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MatchKind::Exact => write!(formatter, "exact id"),
            MatchKind::Normalized => write!(formatter, "one spelling variant"),
            MatchKind::Fuzzy { similarity, lead } => write!(
                formatter,
                "one near miss (similarity {similarity:.2}, leading the runner-up by {lead:.2})"
            ),
            MatchKind::Alias => write!(
                formatter,
                "the product's former default for this model, declared as an alias for that \
                 listed id"
            ),
        }
    }
}

/// The listed entry the configured id resolved to.
#[derive(Clone, Debug, PartialEq)]
pub struct MatchedModelId {
    /// The id the endpoint lists, i.e. the entry the limits are read from.
    pub provider_id: String,
    pub kind: MatchKind,
}

/// No listed entry was adopted for the configured id, and why.
#[derive(Clone, Debug, PartialEq)]
pub struct UnmatchedModelId {
    pub configured: String,
    /// Every id the listing offered, in listing order.
    pub listed: Vec<String>,
    /// The nearest entry and its similarity, among the entries that carry the
    /// same version numbers (a near miss is never compared across them).
    pub best: Option<(String, f64)>,
    /// The entries whose scores are too close to separate, when the lead was the
    /// reason nothing was adopted.
    pub tied: Vec<String>,
}

impl std::fmt::Display for UnmatchedModelId {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.listed.is_empty() {
            return write!(
                formatter,
                "the listing names no model at all, so {:?} cannot be identified among them",
                self.configured
            );
        }
        write!(
            formatter,
            "the listing offers {} and none of them is {:?}",
            quoted(&self.listed),
            self.configured
        )?;
        if !self.tied.is_empty() {
            write!(
                formatter,
                "; {} tie within the {FUZZY_MINIMUM_LEAD:.2} a choice needs, so adopting one \
                 of them would be a guess",
                quoted(&self.tied)
            )?;
        } else if let Some((id, similarity)) = &self.best {
            write!(
                formatter,
                "; the nearest is {id:?} at similarity {similarity:.2}, under the \
                 {FUZZY_MINIMUM_SIMILARITY:.2} a match needs"
            )?;
        } else {
            write!(
                formatter,
                "; no listed id carries the version numbers {:?} does, and a near miss is only \
                 compared among entries that do",
                self.configured
            )?;
        }
        write!(
            formatter,
            " — pass `--model` with the id the endpoint lists, or declare the window with \
             `--context-window <tokens> --max-output-tokens <tokens>`"
        )
    }
}

impl std::error::Error for UnmatchedModelId {}

fn quoted(values: &[String]) -> String {
    const SHOWN: usize = 8;
    let shown: Vec<String> = values
        .iter()
        .take(SHOWN)
        .map(|value| format!("{value:?}"))
        .collect();
    if values.len() > SHOWN {
        format!("{} and {} more", shown.join(", "), values.len() - SHOWN)
    } else {
        shown.join(", ")
    }
}

/// The id the configured model is listed under, or the reason none was adopted.
pub fn match_model_id(
    configured: &str,
    listed: &[&str],
) -> Result<MatchedModelId, UnmatchedModelId> {
    if listed.contains(&configured) {
        return Ok(MatchedModelId {
            provider_id: configured.to_string(),
            kind: MatchKind::Exact,
        });
    }
    let target = variants(configured);
    let normalized: Vec<&str> = listed
        .iter()
        .copied()
        .filter(|id| !variants(id).is_disjoint(&target))
        .collect();
    if normalized.len() == 1 {
        return Ok(MatchedModelId {
            provider_id: normalized[0].to_string(),
            kind: MatchKind::Normalized,
        });
    }
    let unmatched = |best: Option<(String, f64)>, tied: Vec<String>| UnmatchedModelId {
        configured: configured.to_string(),
        listed: listed.iter().map(|id| (*id).to_string()).collect(),
        best,
        tied,
    };
    let version = numbers(configured);
    let mut scored: Vec<(&str, f64)> = listed
        .iter()
        .copied()
        .filter(|id| numbers(id) == version)
        .map(|id| (id, similarity(configured, id)))
        .collect();
    scored.sort_by(|a, b| b.1.total_cmp(&a.1));
    let Some((best_id, best)) = scored.first().copied() else {
        return Err(unmatched(None, Vec::new()));
    };
    let lead = best - scored.get(1).map(|(_, score)| *score).unwrap_or(0.0);
    if best < FUZZY_MINIMUM_SIMILARITY {
        return Err(unmatched(Some((best_id.to_string(), best)), Vec::new()));
    }
    if lead < FUZZY_MINIMUM_LEAD {
        let tied = scored
            .iter()
            .filter(|(_, score)| best - score < FUZZY_MINIMUM_LEAD)
            .map(|(id, _)| (*id).to_string())
            .collect();
        return Err(unmatched(Some((best_id.to_string(), best)), tied));
    }
    Ok(MatchedModelId {
        provider_id: best_id.to_string(),
        kind: MatchKind::Fuzzy {
            similarity: best,
            lead,
        },
    })
}

/// The canonical spelling of an id: lowercase, `_`, `:` and whitespace folded to
/// one `-`, and a leading `models/` removed.
fn canonical(id: &str) -> String {
    let lowered = id.trim().to_lowercase();
    let mut canonical = String::new();
    let mut separator = false;
    for character in lowered.strip_prefix("models/").unwrap_or(&lowered).chars() {
        if character == '_' || character == ':' || character.is_whitespace() {
            if !separator {
                canonical.push('-');
            }
            separator = true;
        } else {
            canonical.push(character);
            separator = false;
        }
    }
    canonical
}

/// The spellings an id may legitimately appear as: its canonical form, and the
/// tail after a `vendor/` path.
fn variants(id: &str) -> HashSet<String> {
    let canonical = canonical(id);
    let mut variants = HashSet::from([canonical.clone()]);
    if let Some((_, tail)) = canonical.rsplit_once('/') {
        variants.insert(tail.to_string());
    }
    variants
}

/// The runs of ASCII digits in an id, compared before a near miss is scored so a
/// different version number is never a near miss.
fn numbers(id: &str) -> Vec<String> {
    id.split(|character: char| !character.is_ascii_digit())
        .filter(|part| !part.is_empty())
        .map(str::to_owned)
        .collect()
}

/// 1 minus the edit distance over the longer canonical length (Dim's
/// `similarity`).
fn similarity(a: &str, b: &str) -> f64 {
    let (a, b) = (canonical(a), canonical(b));
    let longest = a.len().max(b.len());
    if longest == 0 {
        return 1.0;
    }
    let mut row: Vec<usize> = (0..=b.len()).collect();
    for (index, left) in a.bytes().enumerate() {
        let mut diagonal = row[0];
        row[0] = index + 1;
        for (other, right) in b.bytes().enumerate() {
            let previous = row[other + 1];
            row[other + 1] = (row[other + 1] + 1)
                .min(row[other] + 1)
                .min(diagonal + usize::from(left != right));
            diagonal = previous;
        }
    }
    1.0 - row[b.len()] as f64 / longest as f64
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The two ids a real OpenAI-compatible endpoint lists for this product.
    const LISTING: &[&str] = &["deepseek-flash", "deepseek-v4-pro"];

    #[test]
    fn the_configured_spelling_itself_is_matched_before_anything_else() {
        let matched = match_model_id("deepseek-v4-pro", LISTING).expect("listed verbatim");
        assert_eq!(matched.provider_id, "deepseek-v4-pro");
        assert_eq!(matched.kind, MatchKind::Exact);
    }

    #[test]
    fn one_spelling_variant_of_the_same_id_is_that_model() {
        for configured in [
            "DeepSeek-V4-Pro",
            "deepseek_v4_pro",
            "deepseek:v4:pro",
            "  deepseek-v4-pro  ",
            "models/DeepSeek-V4-Pro",
            "deepseek-ai/DeepSeek-V4-Pro",
        ] {
            let matched =
                match_model_id(configured, LISTING).expect("one spelling variant is the model");
            assert_eq!(
                matched.provider_id, "deepseek-v4-pro",
                "configured {configured:?}"
            );
            assert_eq!(matched.kind, MatchKind::Normalized, "{configured:?}");
        }
    }

    #[test]
    fn two_entries_that_spell_one_id_alike_are_ambiguous_and_adopted_by_neither() {
        let error = match_model_id(
            "DeepSeek-V4-Pro",
            &["deepseek-v4-pro", "models/DeepSeek_V4_Pro"],
        )
        .expect_err("two entries, one model, no way to tell which");
        assert!(error.listed.len() == 2, "{error}");
        assert_eq!(error.tied.len(), 2, "both entries tie: {error}");
        let message = error.to_string();
        assert!(message.contains("DeepSeek-V4-Pro"), "{message}");
        assert!(message.contains("deepseek-v4-pro"), "{message}");
        assert!(message.contains("guess"), "{message}");
    }

    #[test]
    fn a_listing_that_does_not_offer_the_model_is_refused_rather_than_guessed() {
        // The id this product shipped as its default, against what the endpoint
        // does list. Matching adopts nothing here: `deepseek-flash` drops the
        // version number the configured id carries, and a near miss is only
        // scored among entries with the same version numbers. That this pair
        // really is one model is a product fact, so it is declared as an exact
        // alias in [`crate::limits`] — where the listing's own declaration is
        // required too — never inferred from resemblance here.
        let error = match_model_id("deepseek-v4-flash", LISTING)
            .expect_err("a different id is a different model");
        let message = error.to_string();
        assert!(message.contains("deepseek-v4-flash"), "{message}");
        assert!(message.contains("deepseek-flash"), "{message}");
        assert!(message.contains("deepseek-v4-pro"), "{message}");
        assert!(message.contains("similarity"), "{message}");
        let (nearest, similarity) = error.best.clone().expect("a comparable entry");
        assert_eq!(nearest, "deepseek-v4-pro");
        assert!(similarity < FUZZY_MINIMUM_SIMILARITY, "{similarity}");
    }

    #[test]
    fn an_entry_with_a_different_version_number_is_not_even_compared() {
        // One character away, and still not the model: 4 is not 3.
        let error = match_model_id("deepseek-v4-lite", &["deepseek-v3-lite"])
            .expect_err("a version number is part of the model");
        let message = error.to_string();
        assert!(message.contains("version numbers"), "{message}");
        assert_eq!(error.best, None);
    }

    #[test]
    fn a_near_miss_that_clears_both_thresholds_is_matched() {
        // A dot for a dash: the same version numbers, one edit apart.
        let matched = match_model_id("deepseek-v4.pro", LISTING).expect("one edit apart");
        assert_eq!(matched.provider_id, "deepseek-v4-pro");
        match matched.kind {
            MatchKind::Fuzzy { similarity, lead } => {
                assert!(similarity >= FUZZY_MINIMUM_SIMILARITY, "{similarity}");
                assert!(lead >= FUZZY_MINIMUM_LEAD, "{lead}");
            }
            other => panic!("expected a near miss, got {other:?}"),
        }
    }

    #[test]
    fn a_near_miss_without_a_lead_over_the_runner_up_is_refused() {
        let error = match_model_id("deepseek-v4-pro-x", &["deepseek-v4-pro", "deepseek-v4-prx"])
            .expect_err("two entries this close are a coin toss");
        assert_eq!(error.tied.len(), 2, "{error}");
        assert!(error.to_string().contains("guess"), "{error}");
    }

    #[test]
    fn a_near_miss_under_the_similarity_threshold_is_refused() {
        let error = match_model_id("deepseek-v4-ultra-long-name", &["deepseek-v4-pro"])
            .expect_err("one shared version number is not a model");
        let (id, similarity) = error.best.clone().expect("a comparable entry");
        assert_eq!(id, "deepseek-v4-pro");
        assert!(similarity < FUZZY_MINIMUM_SIMILARITY, "{similarity}");
        assert!(error.tied.is_empty(), "no tie, only distance: {error}");
        assert!(error.to_string().contains("similarity"), "{error}");
    }

    #[test]
    fn an_empty_listing_is_refused_and_says_so() {
        let error = match_model_id("deepseek-v4-pro", &[]).expect_err("nothing listed");
        assert!(error.to_string().contains("no model"), "{error}");
    }

    #[test]
    fn the_canonical_spelling_and_similarity_follow_upstream() {
        assert_eq!(canonical("  models/DeepSeek_V4:Pro  "), "deepseek-v4-pro");
        assert_eq!(canonical("deepseek__v4"), "deepseek-v4");
        assert_eq!(canonical("deepseek.v4"), "deepseek.v4");
        let tail = variants("vendor/deepseek-v4-pro");
        assert!(tail.contains("deepseek-v4-pro"), "{tail:?}");
        assert!(tail.contains("vendor/deepseek-v4-pro"), "{tail:?}");
        assert_eq!(numbers("deepseek-v4-pro-0324"), vec!["4", "0324"]);
        assert_eq!(numbers("deepseek-flash"), Vec::<String>::new());
        assert_eq!(similarity("DeepSeek_V4_Pro", "deepseek-v4-pro"), 1.0);
        assert_eq!(
            similarity("deepseek-v4-pro", "deepseek-v4.pro"),
            similarity("deepseek-v4.pro", "deepseek-v4-pro"),
            "one distance, either order"
        );
    }
}
