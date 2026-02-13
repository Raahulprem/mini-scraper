# Mini Scraper Setup
1. Create folder & unzip this package.
2. Run:
   python3 -m venv .venv && source .venv/bin/activate
   pip install requests beautifulsoup4 lxml pandas tenacity
3. Place your CSV (with column 'profile_url') in the same folder, e.g. cozymeal.csv.
4. Run:
   python scrape_csv.py --input cozymeal.csv --output cozymeal_enriched.csv --config config.json
5. The script will fetch each page, extract data, and save an enriched CSV.
