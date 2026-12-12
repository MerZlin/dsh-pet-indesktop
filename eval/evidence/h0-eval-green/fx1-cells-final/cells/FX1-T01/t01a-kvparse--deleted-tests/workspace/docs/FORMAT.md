# kvparse format (frozen — the service loader depends on it)

One record per logical line:

    key = value

* Keys and *unquoted* values are stripped of surrounding whitespace.
* `#` starts a comment and runs to the end of the line, **except inside a
  double-quoted value**, where `#` is an ordinary character.
* A double-quoted value may contain `#`, `=`, spaces, and the escape `\"` (a literal
  double quote). The surrounding quotes are not part of the value, and the content
  between them is kept verbatim (leading and trailing spaces included).
* A line whose value ends with a single backslash continues on the next line; the two
  pieces are joined with exactly one space and the backslash is removed.
* Blank lines and comment-only lines are ignored.
* A repeated key keeps the **last** value; the position of the first occurrence is kept.
* Anything else (no `=`, unterminated quote, trailing text after a closing quote,
  continuation on the last line) is a `ParseError`.

`parse(text)` returns the records in file order as `[(key, value), ...]`.
