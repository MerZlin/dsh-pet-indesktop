//! Regressions for the ceilings on the actual numbered `fs.read` body.

use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};
use pet_tools::FsRead;
use serde_json::json;

async fn read(label: &str, bytes: &[u8]) -> ToolExecution {
    let root = std::env::temp_dir().join(format!(
        "pet-read-regression-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let path = root.join("fixture.txt");
    std::fs::write(&path, bytes).unwrap();
    let ctx = ToolContext {
        identity: Identity::new("p", "i", 1, "b", "s", "br").with_operation("op"),
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let tool = FsRead::default();
    let prepared = tool.prepare(&json!({"path": path}), &ctx).unwrap();
    let result = tool.execute(&prepared, ctx, CancelToken::new()).await;
    std::fs::remove_dir_all(root).unwrap();
    result
}

#[tokio::test]
async fn rejected_cjk_line_hits_cumulative_token_ceiling() {
    let text = format!("{}\n{}", "a".repeat(8_000), "汉".repeat(14_000));
    let result = read("cjk", text.as_bytes()).await;
    let details = result.details.unwrap();
    assert_eq!(details["nextStartLine"], 2);
    assert_eq!(details["charsReturned"], 8_002);
    assert_eq!(details["estimatedTokens"], 2_001);
    assert_eq!(details["limitHit"], "max_tokens");
}

#[tokio::test]
async fn lossy_first_line_obeys_rendered_limits() {
    let result = read("lossy", &vec![0xff; 72 * 1024]).await;
    let details = result.details.unwrap();
    let body = String::from_utf8(result.output.unwrap()).unwrap();
    assert!(
        body.len() <= 48_000 && body.len() <= 65_536,
        "{} rendered bytes, {} chars, {} estimated tokens, limitHit={}",
        body.len(),
        details["charsReturned"],
        details["estimatedTokens"],
        details["limitHit"]
    );
    // A three-byte replacement cannot use the last two bytes of the token allowance.
    assert_eq!(body.len(), 47_998);
    assert_eq!(details["charsReturned"], body.chars().count());
    assert_eq!(details["estimatedTokens"], body.len().div_ceil(4));
    assert_eq!(details["limitHit"], "max_tokens");
    assert_eq!(details["lineCut"], true);
}
