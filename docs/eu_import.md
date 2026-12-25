# EU XML import

Run the GitHub Actions workflow "Import EU XML" using Run workflow. Configure
the repository Actions secret DATABASE_URL with the Neon connection string.
The workflow scans data/ recursively for XML and ZIP files. It does not run
automatically on push. Run it after the PR is merged to the default branch.

For local use, set DATABASE_URL in the environment, install
psycopg2-binary, and run python import_eu_xml.py. Optional positional
arguments are XML/ZIP paths or glob patterns.

The importer reads Pesticides/Substances and its Product children. Product_code
is matched against available EU, product, Annex I and codex code columns
discovered through information_schema. Codes are normalized before comparison.
When no unique code matches, normalized name_en, aliases and name_vi are tried.
Ambiguous matches are skipped. The Actions log lists the discovered columns,
sample rows, XML code/name pairs, match counts and unmatched codes. It uses
MRL and ApplicationDate, entry_force and directive, and the available
Substances_ft and MRL_ft notes. Dated NewMRL values are separate changes.
Undated NewMRL placeholders and nonnumeric MRLs are skipped. These exports
do not provide CAS or publication dates. Existing ingredient metadata is
preserved. Missing dates are stored as NULL where applicable.

The eight exports do not include Regulation (EU) 2026/1546. The importer
also includes the three mango MRLs from Annex V, fruit group 0100000, of
https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32026R1546
These are 0.01 mg/kg at the limit of determination, applicable from
2027-01-29. Article 2 contains transitional provisions. This supplement
is limited to mango.

The summary reports input rows, matched and unmatched rows and distinct
commodity codes, skipped rows, and inserted and updated MRL records.
The import runs in one transaction. Applicable records are reconciled by
date while future records remain upcoming. A repeat run matches the same
ingredient, commodity, document and application date.

## Required dates and columns

The eight XML exports contain entry_force and ApplicationDate, plus an export
Creation_Date. They do not contain a publication date or date attributes.
The importer reads explicit publication/adoption metadata when present in
future exports. Entry into force remains the effective date.

At runtime the importer inspects non-null columns in all three target tables.
For a required published_date without source metadata it uses effective_date,
or today's date if both are missing. This is an approximate date for database
compatibility, and the log reports how many documents used it. Existing
effective dates are preserved. Fallbacks for other known metadata columns are
logged by column. Unknown required fields with no safe default stop the
transaction with the table and column name rather than inventing identifiers
or regulatory values.
