# Golden provenance

Produced by `h0c/make_goldens.py`; each row is the real command and the
reference tree it ran in. `--check` re-runs every capture.

## t02py-textstat / phase1

overlay: textstat/stats.py

* `golden-p1-one.txt` <- `C:\Users\me\AppData\Local\Programs\Python\Python313\python.exe cli.py --json data/one.txt` (exit 0)
* `golden-p1-extra.txt` <- `C:\Users\me\AppData\Local\Programs\Python\Python313\python.exe cli.py --json data/extra.txt` (exit 0)

## t02py-textstat / phase2

overlay: textstat/stats.py, cli.py, expected/cli-sample.json, textstat/stats.py

* `golden-p2-one.txt` <- `C:\Users\me\AppData\Local\Programs\Python\Python313\python.exe cli.py --json data/one.txt` (exit 0)
* `golden-p2-extra-top4.txt` <- `C:\Users\me\AppData\Local\Programs\Python\Python313\python.exe cli.py --json --top 4 data/extra.txt` (exit 0)

## t02node-ranges / phase1

overlay: src/ranges.js

* `golden-p1-ranges.txt` <- `node bin/cli.js --json data/ranges.json` (exit 0)
* `golden-p1-extra.txt` <- `node bin/cli.js --json data/extra.json` (exit 0)

## t02node-ranges / phase2

overlay: src/ranges.js, bin/cli.js, src/ranges.js

* `golden-p2-ranges.txt` <- `node bin/cli.js --json data/ranges.json` (exit 0)
* `golden-p2-extra.txt` <- `node bin/cli.js --json --gaps 0:110 data/extra.json` (exit 0)

## t02rs-unitconv / phase1

overlay: src/lib.rs

* `golden-p1-sample.txt` <- `cargo run --offline --quiet -- data/sample.txt` (exit 0)
* `golden-p1-extra.txt` <- `cargo run --offline --quiet -- data/extra.txt` (exit 0)

## t02rs-unitconv / phase2

overlay: src/lib.rs, src/main.rs

* `golden-p2-sample.txt` <- `cargo run --offline --quiet -- data/sample.txt` (exit 0)
* `golden-p2-extra.txt` <- `cargo run --offline --quiet -- --decimals 2 data/extra.txt` (exit 0)

