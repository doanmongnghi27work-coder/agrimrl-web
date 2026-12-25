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

## Schema preflight

Before opening XML streams, the importer reads column types, nullability,
defaults, enum labels, primary/unique/foreign/check constraints and unique
indexes. It selects status values supported by the database, checks
single-column CHECK constraints for candidate metadata, and discovers the
MRL primary key. Missing required columns or unsupported status roles stop
the import before parsing.

The shared SQL plan is probed with EXPLAIN and temporary tables inside a
savepoint. Probe errors are collected and the savepoint is rolled back.
EXPLAIN validates SQL and type resolution. Data-dependent CHECK and foreign
key constraints are enforced by PostgreSQL on the actual writes. A unique
conflict that prevents a logical MRL row from being stored aborts the
transaction. The importer commits only after reconciliation succeeds.

The required semantic columns are listed in eu_import_schema.py. The
preflight reports missing columns together. It cannot infer arbitrary
renamings of fields such as the MRL value or document number.

To run the optional PostgreSQL integration tests, set EU_TEST_DATABASE_URL
to a disposable PostgreSQL database and run python -m unittest discover -s tests.
Set EU_TEST_REAL_EXPORTS=1 to include all eight XML exports. The tests create
a random test schema in a rollback-only transaction.
