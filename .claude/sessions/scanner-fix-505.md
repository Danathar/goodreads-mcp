# scanner/fix-505 (PR #512) - session notes

`series_books` no longer reads the book page. While GraphQL is blocked (#499)
it reads `/series/{id}`: the `SeriesList` and `FullPagePaginationControls`
React props (`GoodreadsClient.parse_react_props`). The result carries a
`note`, and `is_primary` is null (the page does not say).

`/series/{series_id}` is no longer a candidate. Still blocked, with these
Rails pages as candidates: `similar_books` (`/book/similar/{work_id}`),
`author_books` (`/author/list/{author_id}`), `get_editions`
(`/work/editions/{work_id}`), `book_lists` (`/list/book/{work_id}`).

The shared `.claude/session-summary.md` is left to be overwritten by whoever
merges, to avoid conflicts between open PRs.
