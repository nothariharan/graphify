"""Shared limits for the small-corpus bypass: the hook guard and the OpenCode
plugin both tell the agent to grep directly under this size."""

_SMALL_CORPUS_TOKENS_DEFAULT = 50_000
_SMALL_CORPUS_NOTE = (
    'graphify: this project is small (~{tokens} tokens of indexed text), so grep and '
    'direct reads cost fewer tokens here than `graphify query`, and the rule to '
    'query the graph before searching does not apply. Search and read files directly.'
)
_BYTES_PER_TOKEN = 4
# A manifest entry is ~180 bytes, so this caps the parse near 1,000 files, far
# past any corpus that fits under the token limit.
_SMALL_CORPUS_MANIFEST_CAP = 200_000
_NON_TEXT_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".pdf", ".docx", ".xlsx",
    ".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v", ".mp3", ".wav", ".m4a", ".ogg",
})
