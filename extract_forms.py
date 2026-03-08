#!/usr/bin/env python3
"""Extract specific medical forms from Oscar Pro BC as PDFs, named by patient PHN."""

import argparse
import asyncio
import logging
import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv
from playwright.async_api import async_playwright, BrowserContext, Page

load_dotenv()

OSCAR_URL = os.getenv("OSCAR_URL", "")
OSCAR_USER = os.getenv("OSCAR_USER", "")
OSCAR_PASS = os.getenv("OSCAR_PASS", "")
PROVIDER_NAME = os.getenv("PROVIDER_NAME", "")
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "./output"))

TARGET_FORMS = {"BC-AR 2007", "BC-AR 2020", "Rourke2009", "Rourke2017", "Growth Charts"}

FORM_NAME_MAP = {
    "BC-AR 2007": "BCAR2007",
    "BC-AR 2020": "BCAR2020",
    "Rourke2009": "Rourke2009",
    "Rourke2017": "Rourke2017",
    "Growth Charts": "GrowthCharts",
}

MAX_RETRIES = 3

log = logging.getLogger("extract_forms")


async def _goto_with_retry(page: Page, url: str, **kwargs) -> None:
    """Navigate to a URL with retries on timeout/network errors."""
    kwargs.setdefault("timeout", 60000)
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            await page.goto(url, **kwargs)
            return
        except Exception as e:
            if attempt == MAX_RETRIES:
                raise
            log.warning("  Navigation failed (attempt %d/%d): %s — retrying...",
                        attempt, MAX_RETRIES, e)
            await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

async def login(page: Page) -> None:
    """Log in via Okta SSO."""
    log.info("Navigating to Oscar login...")
    await page.goto(f"{OSCAR_URL}/oscar/")
    # Wait for Okta login form
    await page.wait_for_selector("#okta-signin-username", timeout=30000)
    log.info("Okta login page loaded. Filling credentials...")
    await page.fill("#okta-signin-username", OSCAR_USER)
    await page.fill("#okta-signin-password", OSCAR_PASS)
    await page.click("#okta-signin-submit")
    # Wait for redirect back to Oscar
    await page.wait_for_url("**/oscar/**", timeout=60000)
    log.info("Login successful — landed on %s", page.url)


async def ensure_logged_in(page: Page) -> None:
    """Check if session is still valid; re-login if redirected to Okta."""
    if "okta" in page.url.lower() or "/oscar/" not in page.url:
        log.warning("Session expired — re-authenticating...")
        await login(page)


# ---------------------------------------------------------------------------
# Patient list
# ---------------------------------------------------------------------------

async def _fetch_patients_by_status(page: Page, ptstatus: str) -> list[dict]:
    """Paginate through patients with given status filter, return list of dicts."""
    patients = []
    offset = 0
    page_size = 100
    seen_demo_nos: set[str] = set()

    while True:
        url = (
            f"{OSCAR_URL}/oscar/demographic/demographiccontrol.jsp"
            f"?keyword=&search_mode=search_name&displaymode=Search"
            f"&dboperation=search_titlename&orderby=last_name,%20first_name"
            f"&limit1={offset}&limit2={page_size}"
            f"&ptstatus={ptstatus}&firstPageShowIntegratedResults=false"
        )
        log.info("Fetching patients offset=%d (status=%s) ...", offset, ptstatus)
        await page.goto(url, timeout=60000)
        await ensure_logged_in(page)

        rows = await page.query_selector_all("tr.odd, tr.even")
        if not rows:
            log.info("No more patient rows at offset=%d — done.", offset)
            break

        for row in rows:
            # Extract demographic_no from onclick in the first link
            first_link = await row.query_selector("td.demoIdSearch a")
            if not first_link:
                continue
            onclick = await first_link.get_attribute("onclick") or ""
            m = re.search(r"demographic_no=(\d+)", onclick)
            if not m:
                continue
            demo_no = m.group(1)

            if demo_no in seen_demo_nos:
                continue
            seen_demo_nos.add(demo_no)

            # Name
            name_td = await row.query_selector("td.name")
            name = (await name_td.inner_text()).strip() if name_td else ""

            # Doctor
            doctor_td = await row.query_selector("td.doctor")
            doctor = (await doctor_td.inner_text()).strip() if doctor_td else ""

            patients.append({
                "demographic_no": demo_no,
                "name": name,
                "doctor": doctor,
            })

        log.info("  ... got %d rows this page (total so far: %d)", len(rows), len(patients))

        if len(rows) < page_size:
            break
        offset += page_size

    return patients


async def get_all_patients(page: Page) -> list[dict]:
    """Paginate through all active patients, return list of dicts."""
    log.info("=== Fetching active patients ===")
    return await _fetch_patients_by_status(page, "active")


async def get_phn(page: Page, demographic_no: str) -> tuple[str, str]:
    """Fetch PHN (Health Insurance #) and patient name from their demographic detail page.

    Returns (phn, full_name) — either may be empty string if not found.
    """
    url = (
        f"{OSCAR_URL}/oscar/demographic/demographiccontrol.jsp"
        f"?demographic_no={demographic_no}&displaymode=edit&dboperation=search_detail"
    )
    await _goto_with_retry(page, url)
    await ensure_logged_in(page)

    phn = ""
    el = await page.query_selector("#healthInsurance li:first-child span.info")
    if el:
        phn = (await el.inner_text()).strip()

    # Extract patient name from the page title or demographic fields
    name = ""
    name_el = await page.query_selector("input[name='last_name']")
    if name_el:
        last = (await name_el.get_attribute("value") or "").strip()
        first_el = await page.query_selector("input[name='first_name']")
        first = (await first_el.get_attribute("value") or "").strip() if first_el else ""
        if last or first:
            name = f"{last}, {first}" if last and first else last or first

    return phn, name


# ---------------------------------------------------------------------------
# Forms discovery
# ---------------------------------------------------------------------------

# Map from JSP filename patterns to canonical form names
JSP_TO_FORM = {
    "formBCAR2020": "BC-AR 2020",
    "formBCAR2007": "BC-AR 2007",
    "formbcar": "BC-AR 2007",  # older naming
    "formrourke2009": "Rourke2009",
    "formrourke2017": "Rourke2017",
    "formGrowthChart": "Growth Charts",
}


def _parse_obs_date(raw: str) -> str:
    """Parse date from observation span like '18-Jul-2023 12:44' -> '2023-07-18'."""
    raw = raw.strip()
    # Try DD-Mon-YYYY format
    m = re.match(r"(\d{1,2})-(\w{3})-(\d{4})", raw)
    if m:
        from datetime import datetime
        try:
            dt = datetime.strptime(f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "%d-%b-%Y")
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    # Try YYYY-MM-DD already
    m = re.match(r"(\d{4}-\d{2}-\d{2})", raw)
    if m:
        return m.group(1)
    return ""


async def get_forms_list(page: Page, demographic_no: str) -> tuple[list[dict], set[str]]:
    """Get list of target forms for a patient by parsing the encounter page.

    Returns (target_forms, other_form_names) where other_form_names is the set
    of non-target form display names found (for reporting).
    """
    url = (
        f"{OSCAR_URL}/oscar/oscarEncounter/IncomingEncounter.do"
        f"?demographicNo={demographic_no}&providerNo=2"
    )
    await _goto_with_retry(page, url, wait_until="networkidle")
    await ensure_logged_in(page)
    content = await page.content()

    forms_by_id: dict[str, dict] = {}
    other_form_names: set[str] = set()

    # Source 1: Note blocks — <div id="nXXXX" class="rounded-note-inner">
    # Each contains: note-content with form name, obsXXXX span with date,
    # and a View link with direct JSP URL
    for m in re.finditer(
        r'<div id="n(\d+)" class="rounded-note-inner"(.*?)(?=<div id="n\d+"|<div id="nDOC|$)',
        content, re.DOTALL
    ):
        form_id = m.group(1)
        block = m.group(2)

        name_m = re.search(r'note-content[^>]*>([^<]+)', block)
        if not name_m:
            continue
        display_name = name_m.group(1).strip()

        # Check if this is a target form
        matched_type = None
        for jsp_key, form_type in JSP_TO_FORM.items():
            if jsp_key.lower() in block.lower():
                matched_type = form_type
                break
        if not matched_type:
            # Try matching by display name
            for target in TARGET_FORMS:
                if target.lower() in display_name.lower():
                    matched_type = target
                    break
        if not matched_type:
            # Track non-target form names if it looks like a form (has a form JSP URL)
            if re.search(r"/oscar/form/", block):
                other_form_names.add(display_name)
            continue

        # Extract date from obs span
        obs_m = re.search(r'id="obs' + form_id + r'"[^>]*>([^<]+)', block)
        date = _parse_obs_date(obs_m.group(1)) if obs_m else ""

        # Extract form URL
        url_m = re.search(r"/oscar/form/([^'\"]+)", block)
        form_url = url_m.group(0) if url_m else ""
        # Unescape &amp;
        form_url = form_url.replace("&amp;", "&")

        forms_by_id[form_id] = {
            "display_name": display_name,
            "matched_type": matched_type,
            "form_id": form_id,
            "date": date,
            "form_url": form_url,
            "source": "note_block",
        }

    # Source 2: forwardshortcutname.jsp links in sidebar
    for m in re.finditer(
        r'forwardshortcutname\.jsp\?formname=([^&]+)&amp;demographic_no=(\d+)&amp;appointmentNo=\d*&amp;formId=(\d+).*?title="([^"]*)"',
        content, re.DOTALL
    ):
        formname = m.group(1)
        form_id = m.group(3)
        title = m.group(4)

        if form_id in forms_by_id:
            continue  # Already found in note blocks

        # Match form type
        matched_type = None
        for target in TARGET_FORMS:
            if target.lower() in formname.lower() or target.lower().replace(" ", "") in formname.lower().replace(" ", ""):
                matched_type = target
                break
        if not matched_type:
            other_form_names.add(formname)
            continue

        # Extract date from title (e.g. "BC-AR 2020 2023-09-07")
        dm = re.search(r"(\d{4}-\d{2}-\d{2})", title)
        date = dm.group(1) if dm else ""

        form_url = f"/oscar/form/forwardshortcutname.jsp?formname={formname}&demographic_no={demographic_no}&appointmentNo=0&formId={form_id}"

        forms_by_id[form_id] = {
            "display_name": formname,
            "matched_type": matched_type,
            "form_id": form_id,
            "date": date,
            "form_url": form_url,
            "source": "sidebar",
        }

    return list(forms_by_id.values()), other_form_names


# ---------------------------------------------------------------------------
# PDF capture helpers
# ---------------------------------------------------------------------------

async def capture_pdf_download(page: Page, click_action, output_path: Path) -> bool:
    """Click a print button, capture the resulting PDF download, save it."""
    try:
        async with page.expect_download(timeout=60000) as download_info:
            await click_action()
        download = await download_info.value
        output_path.parent.mkdir(parents=True, exist_ok=True)
        await download.save_as(str(output_path))
        size = output_path.stat().st_size
        log.info("  Saved %s (%d bytes)", output_path.name, size)
        if size < 100:
            log.warning("  PDF seems too small — may be empty")
        return True
    except Exception as e:
        log.error("  Failed to capture PDF: %s", e)
        return False


def make_output_path(output_dir: Path, identifier: str, patient_name: str,
                     form_type: str, date: str, existing_paths: set[str]) -> Path:
    """Generate output filename, handling duplicates."""
    safe_form = FORM_NAME_MAP.get(form_type, form_type.replace(" ", ""))
    # Clean patient name for filename: "Last, First" -> "Last_First"
    safe_name = re.sub(r'[^\w\s-]', '', patient_name).strip().replace(' ', '_').replace(',_', '_')
    base = f"{identifier}_{safe_name}_{safe_form}_{date}" if date else f"{identifier}_{safe_name}_{safe_form}"
    path = output_dir / f"{base}.pdf"
    if str(path) not in existing_paths:
        existing_paths.add(str(path))
        return path
    # Handle duplicates
    i = 2
    while True:
        path = output_dir / f"{base}_{i}.pdf"
        if str(path) not in existing_paths:
            existing_paths.add(str(path))
            return path
        i += 1


# ---------------------------------------------------------------------------
# Form-specific download handlers
# ---------------------------------------------------------------------------

def _resolve_form_url(form: dict) -> str:
    """Build full URL for a form entry."""
    fu = form["form_url"]
    if fu.startswith("/"):
        return OSCAR_URL + fu
    return fu


async def download_bcar2007(page: Page, form: dict, output_path: Path) -> bool:
    """Download BC-AR 2007 — click 'Print AR1 & AR2' which triggers a PDF download."""
    await _goto_with_retry(page, _resolve_form_url(form))
    await ensure_logged_in(page)
    await page.wait_for_load_state("networkidle")

    btn = page.locator('input[value="Print AR1 & AR2"]').first
    if not await btn.count():
        btn = page.locator('input[value="Print All"]').first
    if not await btn.count():
        btn = page.locator('input[value="Print"]').first
    if not await btn.count():
        log.warning("  No print button found for BC-AR 2007")
        return False

    return await capture_pdf_download(page, lambda: btn.click(), output_path)


async def download_bcar2020(page: Page, form: dict, output_path: Path) -> bool:
    """Download BC-AR 2020 — click Print, check all boxes in dialog, click dialog Print."""
    await _goto_with_retry(page, _resolve_form_url(form))
    await ensure_logged_in(page)
    await page.wait_for_load_state("networkidle")

    # Click the form's Print button to open the jQuery UI dialog
    btn = page.locator('input[value="Print"]').first
    if not await btn.count():
        log.warning("  No Print button found for BC-AR 2020")
        return False

    await btn.click()
    await page.wait_for_selector(".ui-dialog", state="visible", timeout=10000)

    # Check all print checkboxes via JS helper
    await page.evaluate("printSelectAll()")

    # Click the dialog's Print button
    dialog_btn = page.locator(".ui-dialog-buttonpane button:first-child")
    if not await dialog_btn.count():
        log.warning("  No dialog Print button found for BC-AR 2020")
        return False

    return await capture_pdf_download(page, lambda: dialog_btn.click(), output_path)


async def download_rourke(page: Page, form: dict,
                          output_path: Path, form_type: str) -> list[Path]:
    """Download Rourke form. For Rourke2017, also grab growth graph PDFs if available."""
    saved = []
    form_url = _resolve_form_url(form)
    await _goto_with_retry(page, form_url)
    await ensure_logged_in(page)
    await page.wait_for_load_state("networkidle")

    btn = page.locator('input[value="Print"]').first
    if not await btn.count():
        log.warning("  No Print button found for %s", form_type)
        return saved

    ok = await capture_pdf_download(page, lambda: btn.click(), output_path)
    if ok:
        saved.append(output_path)

    # For Rourke2017, also grab growth graphs
    if form_type == "Rourke2017":
        identifier = output_path.stem.split("_Rourke2017")[0]
        date = form.get("date", "")

        # Need to reload form page after print (form may have submitted)
        await _goto_with_retry(page, form_url)
        await page.wait_for_load_state("networkidle")

        length_link = page.locator('a[name="length"]').first
        if await length_link.count():
            graph_path = output_path.parent / f"{identifier}_Rourke2017_LengthWeight_{date}.pdf"
            ok = await capture_pdf_download(page, lambda: length_link.click(), graph_path)
            if ok:
                saved.append(graph_path)

        # Reload again for next graph
        await _goto_with_retry(page, form_url)
        await page.wait_for_load_state("networkidle")

        head_link = page.locator('a[name="headCirc"]').first
        if await head_link.count():
            graph_path = output_path.parent / f"{identifier}_Rourke2017_HeadCirc_{date}.pdf"
            ok = await capture_pdf_download(page, lambda: head_link.click(), graph_path)
            if ok:
                saved.append(graph_path)

    return saved


async def _capture_growth_chart_pdf(context: BrowserContext, page: Page,
                                     button, output_path: Path) -> bool:
    """Click a Growth Chart print button, intercept the new tab, call go(), capture download."""
    try:
        async with context.expect_page(timeout=30000) as new_page_info:
            await button.click()
        new_page = await new_page_info.value
        await new_page.wait_for_load_state("networkidle", timeout=30000)

        # The new page has go() that auto-fires after 1s to submit form → PDF download
        async with new_page.expect_download(timeout=30000) as dl_info:
            await new_page.evaluate("go()")
        download = await dl_info.value
        output_path.parent.mkdir(parents=True, exist_ok=True)
        await download.save_as(str(output_path))
        size = output_path.stat().st_size
        log.info("  Saved %s (%d bytes)", output_path.name, size)
        await new_page.close()
        return True
    except Exception as e:
        log.error("  Failed to capture Growth Chart PDF: %s", e)
        return False


async def download_growth_charts(context: BrowserContext, page: Page, form: dict,
                                 output_dir: Path, identifier: str,
                                 patient_name: str, date: str,
                                 existing_paths: set[str]) -> list[Path]:
    """Download Growth Charts — multiple print buttons for different chart types."""
    saved = []
    form_url = _resolve_form_url(form)
    await _goto_with_retry(page, form_url)
    await ensure_logged_in(page)
    await page.wait_for_load_state("networkidle")

    # Just grab the first "Print Growth" button (all 6 produce identical output)
    btn = page.locator('input[value="Print Growth"]').first
    if not await btn.count():
        log.warning("  No Print Growth button found for Growth Charts")
        return saved

    path = make_output_path(output_dir, identifier, patient_name,
                            "GrowthCharts", date, existing_paths)
    ok = await _capture_growth_chart_pdf(context, page, btn, path)
    if ok:
        saved.append(path)

    return saved


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

async def process_patient_forms(context: BrowserContext, page: Page,
                                patient: dict, output_dir: Path,
                                dry_run: bool) -> tuple[int, bool, set[str]]:
    """Process all target forms for a single patient.
    Returns (pdfs_saved, had_forms, other_form_names)."""
    demo_no = patient["demographic_no"]
    identifier = patient.get("phn") or demo_no
    log.info("Processing forms for %s (demo_no=%s, id=%s)...", patient["name"], demo_no, identifier)

    all_forms, other_form_names = await get_forms_list(page, demo_no)

    if other_form_names:
        log.info("  Other (non-target) forms present: %s", ", ".join(sorted(other_form_names)))

    # Keep only the most recent entry per form type
    best_by_type: dict[str, dict] = {}
    for f in all_forms:
        ft = f["matched_type"]
        if ft not in best_by_type or f.get("date", "") > best_by_type[ft].get("date", ""):
            best_by_type[ft] = f
    target_forms = list(best_by_type.values())

    if not target_forms:
        log.info("  No target forms found.")
        return 0, False, other_form_names

    log.info("  Found %d target forms: %s",
             len(target_forms),
             ", ".join(f"{f['matched_type']} ({f['date']})" for f in target_forms))

    if dry_run:
        return 0, True, other_form_names

    existing_paths: set[str] = set()
    saved_count = 0

    for f in target_forms:
        form_type = f["matched_type"]
        date = f.get("date", "")
        output_path = make_output_path(output_dir, identifier, patient["name"], form_type, date, existing_paths)

        log.info("  Downloading %s (%s) -> %s", form_type, date, output_path.name)

        try:
            if form_type == "BC-AR 2007":
                ok = await download_bcar2007(page, f, output_path)
                if ok:
                    saved_count += 1

            elif form_type == "BC-AR 2020":
                ok = await download_bcar2020(page, f, output_path)
                if ok:
                    saved_count += 1

            elif form_type in ("Rourke2009", "Rourke2017"):
                paths = await download_rourke(page, f, output_path, form_type)
                saved_count += len(paths)

            elif form_type == "Growth Charts":
                paths = await download_growth_charts(context, page, f, output_dir,
                                                     identifier, patient["name"], date, existing_paths)
                saved_count += len(paths)

            else:
                log.warning("  Unknown form type: %s — skipping", form_type)

        except Exception as e:
            log.error("  Error downloading %s for %s: %s", form_type, patient["name"], e)

    return saved_count, True, other_form_names


async def main():
    parser = argparse.ArgumentParser(description="Extract Oscar forms to PDF")
    parser.add_argument("--dry-run", action="store_true",
                        help="List patients and forms found, don't download")
    parser.add_argument("--demo-no", type=str,
                        help="Process a single patient by demographic_no")
    parser.add_argument("--demo-nos", type=str,
                        help="Comma-separated list of demographic_nos to process")
    parser.add_argument("--headed", action="store_true",
                        help="Run browser in visible (headed) mode")
    parser.add_argument("--limit", type=int,
                        help="Process only first N matching patients")
    parser.add_argument("--limit-with-forms", type=int,
                        help="Keep scanning until N patients with forms are found")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    missing = [v for v in ("OSCAR_URL", "OSCAR_USER", "OSCAR_PASS", "PROVIDER_NAME")
               if not os.getenv(v)]
    if missing:
        log.error("Missing required .env variables: %s", ", ".join(missing))
        sys.exit(1)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not args.headed)
        context = await browser.new_context(accept_downloads=True)
        page = await context.new_page()

        # Step 1: Login
        await login(page)

        # Step 2: Get patients
        if args.demo_no:
            patients = [{
                "demographic_no": args.demo_no,
                "name": "(single patient mode)",
                "doctor": PROVIDER_NAME,
            }]
        elif args.demo_nos:
            patients = [
                {"demographic_no": d.strip(), "name": "(retry mode)", "doctor": PROVIDER_NAME}
                for d in args.demo_nos.split(",")
            ]
        else:
            all_patients = await get_all_patients(page)
            patients = [p for p in all_patients if p["doctor"] == PROVIDER_NAME]
            log.info("Found %d patients for provider '%s' (out of %d total)",
                     len(patients), PROVIDER_NAME, len(all_patients))

        if args.limit:
            patients = patients[:args.limit]

        # Step 3-5: Process each patient — look up PHN, discover forms, download
        total_pdfs = 0
        patients_with_forms = 0
        patients_scanned = 0
        all_other_forms: set[str] = set()

        errors = []
        for pat in patients:
            if args.limit_with_forms and patients_with_forms >= args.limit_with_forms:
                break

            patients_scanned += 1

            try:
                phn, real_name = await get_phn(page, pat["demographic_no"])
                pat["phn"] = phn
                if real_name:
                    pat["name"] = real_name

                log.info("--- Scanning %s (demo_no=%s, PHN=%s) [%d with forms so far, %d scanned] ---",
                         pat["name"], pat["demographic_no"], phn or "N/A",
                         patients_with_forms, patients_scanned)

                count, had_forms, other_forms = await process_patient_forms(context, page, pat, OUTPUT_DIR, args.dry_run)
                total_pdfs += count
                all_other_forms.update(other_forms)
                if had_forms:
                    patients_with_forms += 1
            except Exception as e:
                log.error("!!! Error processing %s (demo_no=%s): %s — skipping",
                          pat["name"], pat["demographic_no"], e)
                errors.append((pat["name"], pat["demographic_no"], str(e)))

        log.info("=== Done. %d PDFs saved to %s (scanned %d patients, %d had forms) ===",
                 total_pdfs, OUTPUT_DIR, patients_scanned, patients_with_forms)
        if all_other_forms:
            log.info("=== Non-target form types encountered (not downloaded): ===")
            for name in sorted(all_other_forms):
                log.info("  %s", name)
        if errors:
            log.warning("=== %d patients had errors and were skipped: ===", len(errors))
            for name, demo, err in errors:
                log.warning("  %s (demo_no=%s): %s", name, demo, err)

        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
