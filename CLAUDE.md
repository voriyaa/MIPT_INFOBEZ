# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

A personal budget tracker built with Django 5.2, SQLite, and Python 3.12+ for a university information security course. It runs locally only, on loopback HTTP. The UI, user-facing messages, and README are in Russian; keep new UI strings in Russian. There is a single Django app, `finance`, and the project package is `config`.

## Commands

Every command needs a `.env` with `DJANGO_SECRET_KEY` (50+ chars). `settings.py` raises `ImproperlyConfigured` without one. Run `python scripts/setup.py` once to create `.env`, `data/`, and `backups/` (it never overwrites an existing `.env`). A local venv lives in `.venv/`.

```sh
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py collectstatic --noinput        # required after editing static/ (WhiteNoise manifest storage)
python manage.py runserver 127.0.0.1:8000 --nostatic

# Checks (same as CI: .github/workflows/tests.yml, Ubuntu + Windows, plus a Docker job)
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
python manage.py test finance.tests.FinanceTests.test_decimal_cents_exact   # single test

# Docker (Gunicorn; entrypoint runs migrations; port bound to 127.0.0.1 only)
docker compose up --build -d --wait
docker compose exec web python manage.py test

# Demo data for an existing, empty account
python manage.py seed_demo <username>

# Offline SQLite backup/restore (stdlib only; stop the app first)
python scripts/database.py backup --file backups/name.sqlite3
python scripts/database.py restore --file backups/name.sqlite3 --confirm-stopped
```

## Architecture and invariants

- **Money is stored as integer kopecks** in `amount_cents` (`BigIntegerField`). Forms take a `Decimal` `amount` field: `MoneyForm.clean()` in `finance/forms.py` converts it to cents on the instance, and `__init__` converts back for editing. Display goes through the `money` template filter (`finance/templatetags/money.py`), which uses integer math only. Never use floats for money. Limits: 0.01 to 9 999 999 999.99 ₽ (`MAX_CENTS`), enforced in the form and by DB `CheckConstraint`s.
- **Per-user isolation is the core security property.** Every queryset in views filters by `owner=request.user`. Objects are fetched with `get_object_or_404(Model, pk=pk, owner=request.user)`. Forms take a `user=` kwarg, set `instance.owner` themselves, and limit `category` querysets to that user, so `owner` is never a form field. Any new view or form must follow this pattern. The tests check isolation and owner forgery.
- **Model-level validation always runs.** `Category`, `Transaction`, and `BudgetLimit` override `save()` to call `full_clean()`. `clean()` enforces that the category owner matches the record owner, the category kind matches the transaction kind, limits apply only to expense categories on the first day of a month, and a used category can't change kind. Categories are `on_delete=PROTECT` from transactions and limits; the `delete` view catches `ProtectedError`.
- **Views** (`finance/views.py`) are function-based. Writes run inside `transaction.atomic()`. Deletes for all three entities share one generic `delete` view, parameterized by an `entity` kwarg from `finance/urls.py`, and require a POST confirmation. `filtered(request)` applies the `FilterForm` and is shared by the transactions list, the report, and CSV export. An invalid filter yields `qs.none()` (and a 400 for export).
- **Aggregations** live in `finance/services.py`: `totals()`, `limit_statuses()`, and `month_end()`.
- **CSV export** uses a `;` delimiter, a UTF-8 BOM, and `,` as the decimal separator. Text fields go through `csv_safe()` to prevent formula injection.
- **Registration** creates five default categories atomically with the user.
- **Settings** (`config/settings.py`) read `.env` with a minimal parser and no interpolation. `DEBUG` is off by default. The DB path is `$DATA_DIR/budget.sqlite3` (default `data/`). SQLite uses `transaction_mode: IMMEDIATE`. Static files are served by WhiteNoise with `CompressedManifestStaticFilesStorage`; tests override this to plain storage.
- **Templates** live in the top-level `templates/` directory (no external CDNs). `static/app.js` only filters category options by kind for usability, and the server repeats that validation.
- **`scripts/database.py`** uses only the standard library so it runs without Django. Backups never overwrite existing files. Restore validates integrity, foreign keys, and required tables, writes a `before-restore-*` safety copy, and refuses to run if `-wal`/`-journal` files exist. The tests import it directly (`from scripts.database import ...`).
