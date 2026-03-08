# oscar-form-extractor

Extract medical forms (BC-AR, Rourke, Growth Charts) from [Oscar Pro](https://oscar-emr.com/) BC as PDFs using Playwright browser automation.

Automates the tedious process of opening each patient's chart, navigating to each form, and printing to PDF. Processes all active patients for a given provider, saving PDFs named by PHN and form type.

## Supported Forms

- **BC-AR 2007** — Antenatal Record Part 1 & 2
- **BC-AR 2020** — Antenatal Record (all sections)
- **Rourke2009** — Rourke Baby Record
- **Rourke2017** — Rourke Baby Record (including Length/Weight and Head Circumference growth graphs)
- **Rourke2020** — Rourke Baby Record
- **Growth Charts** — Growth chart printout

Only the most recent copy of each form type per patient is downloaded.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- An Oscar Pro BC instance with Okta SSO login

## Setup

```bash
git clone https://github.com/YOUR_USERNAME/oscar-form-extractor.git
cd oscar-form-extractor

# Install dependencies
uv sync
uv run playwright install chromium

# Configure credentials
cp .env.example .env
# Edit .env with your Oscar URL, username, password, and provider name
```

### `.env` Configuration

| Variable | Description | Example |
|----------|-------------|---------|
| `OSCAR_URL` | Base URL of your Oscar instance | `https://your-oscar.example.com` |
| `OSCAR_USER` | Okta login username | `jsmith` |
| `OSCAR_PASS` | Okta login password | `your_password` |
| `PROVIDER_NAME` | Provider name as shown in Oscar's Doctor column | `Smith MSP 12` |
| `OUTPUT_DIR` | Directory for saved PDFs (default: `./output`) | `./output` |

## Usage

```bash
# Full run — all active patients for your provider
uv run python extract_forms.py

# Dry run — list patients and forms without downloading
uv run python extract_forms.py --dry-run

# Single patient by demographic number
uv run python extract_forms.py --demo-no 12345

# Retry specific patients
uv run python extract_forms.py --demo-nos 12345,67890,11111

# Visible browser (useful for debugging)
uv run python extract_forms.py --headed

# Limit to first N patients
uv run python extract_forms.py --limit 10

# Verbose logging
uv run python extract_forms.py -v
```

### Running Overnight

For large patient lists (1000+), pipe output to a log file:

```bash
uv run python extract_forms.py 2>&1 | tee output/run.log
```

The script handles transient network errors with automatic retries and will skip patients that fail after 3 attempts, reporting them at the end.

## Output

PDFs are saved to the output directory with the naming convention:

```
{PHN}_{LastName}_{FirstName}_{FormType}_{YYYY-MM-DD}.pdf
```

Examples:
- `9876543210_Smith_John_BCAR2020_2023-09-07.pdf`
- `9876543210_Smith_John_Rourke2017_2022-03-01.pdf`
- `9876543210_Smith_John_Rourke2017_LengthWeight_2022-03-01.pdf`
- `9876543210_Smith_John_GrowthCharts_2024-01-15.pdf`

If a patient has no PHN on file, the demographic number is used instead.

## Compatibility

Built and tested against **Oscar Pro BC 1.18.20** with Okta SSO. Other Oscar versions or login methods may require modifications — in particular:

- The `login()` function assumes Okta SSO with `#okta-signin-username` / `#okta-signin-password` fields. Non-Okta instances will need a different login flow.
- Form HTML structure (print buttons, dialog selectors) may differ across Oscar versions.

## License

MIT
