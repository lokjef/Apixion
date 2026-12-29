# Contributing

Thanks for helping improve Apixion!

## Before opening a pull request

1. Open an issue first for large changes so the approach can be discussed.
2. Keep changes focused and avoid committing local configuration, credentials, databases, logs, or user files.
3. Add or update tests for behavior changes, especially security-sensitive behavior.
4. Update both `README.md` and `README.ru.md` when user-visible setup or behavior changes.
5. Keep compatibility with Python 3.11+ unless the project explicitly changes its supported baseline.

## Local checks

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile *.py
```

## Pull requests

Describe the motivation, the behavior change, how it was tested, and any migration or configuration impact. Never include real tokens, API keys, personal data, or private logs in a pull request.
