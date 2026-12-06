# Session notes: similar_books page fallback (#505)

`similar_books` falls back to the `/book/similar/{work_id}` page when GraphQL is
blocked. It reads the work id off the lookup (`work{ id legacyId }`) or the
`.xml` book page, then the `SimilarBooksList` props (about 20 books; the first
list is the book itself and is skipped). Fixture:
`tests/fixtures/similar-2792775.html`. Tests: `tests/test_graphql_blocked.py`.

Watch: the `work{ id legacyId }` selection has not run against live GraphQL.
Still blocked: `author_books`, `get_editions`, `book_lists`.
