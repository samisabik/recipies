# Recipies — Project Notes

Personal recipe / grocery webapp. Streamlit + SQLite + Anthropic API.

## Layout
- `app.py` — Streamlit entry point. Run with `streamlit run app.py`.
- `core/db.py` — SQLite layer. DB lives at `data/recipes.db`.
- `core/generator.py` — Anthropic SDK call to write a new week. Loads both prompt files from `prompts/`.
- `prompts/cookbook_brief.md` — taste preferences (girlfriend-editable from the UI).
- `prompts/prompt_format.md` — schema, tool calling, output rules (code-only, never exposed in the UI).
- `data/recipes.db` — SQLite database (single source of truth).
- `.streamlit/config.toml` — toolbar/theme overrides for the local home app.

## Rules
- Edit existing files; don't create new ones unless required.
- Don't add comments unless the logic is non-obvious.
- Don't commit unless explicitly asked.
- Don't write tests, READMEs, or docs unless asked.
