# 🍳 Weekly Cookbook

A cosy little webapp that plans your week of meals and builds the grocery list for you.

Built with [Streamlit](https://streamlit.io), a pinch of SQLite, and a sprinkle of [Claude](https://www.anthropic.com).

## ✨ What it does

- 📅 Plans a fresh week of recipes
- 🤖 Writes new recipes with the Anthropic API, tuned to your taste
- 🛒 Turns the week into a tidy grocery list
- 💾 Keeps everything in a local SQLite database

## 🚀 Get cooking

```sh
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...   # needed for recipe generation
streamlit run app.py
```

That's it — the app opens in your browser. 🎉

## 🗂️ Where things live

| Path | What's inside |
|------|---------------|
| `app.py` | The Streamlit app |
| `core/db.py` | SQLite storage |
| `core/generator.py` | Talks to Claude to write a new week |
| `prompts/` | Taste preferences + the recipe format |
| `data/recipes.db` | Your recipes (stays on your machine) |

## 🔑 Secrets

`ANTHROPIC_API_KEY` and the optional `GENERATE_PASSWORD` are read from the
environment — never stored in the repo. See `DEPLOY.md` for deployment notes.

---

Made with 🥕 and good intentions.
