# Contributing to PDF-Dark-Mode-Converter

Contributions, bug reports, and edge-case PDF test additions are welcome.

## Local Setup
```bash
git clone https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
cd PDF-Dark-Mode-Converter
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Running Tests
```bash
pytest -v tests/test_suite.py
python tests/verify_pdf.py --run-unit-tests
```

If you want to verify a converted PDF visually and measure pixel background/glare ratios:
```bash
python tests/verify_pdf.py --pdf "your-doc (Dark Mode).pdf" --theme warm-charcoal
```

## Guidelines
- Keep OKLab/WCAG contrast checks passing across all 4 themes (`>= 7.0:1` body ink, `>= 5.5:1` accents/secondary ink).
- Never commit copyrighted `.pdf` files or screenshots of copyrighted documents. Use synthetic PDFs generated in `tests/` for new test cases.
