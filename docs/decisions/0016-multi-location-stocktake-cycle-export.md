# Decision 0016: Export latest counts across a stocktake cycle

Coordinated stocktakes can span 2–20 locations, and each location can be restarted and posted independently. The cycle progress page showed the latest attempt for each location but offered no combined handoff for operators reconciling several sites.

Add a streamed, tenant-scoped CSV export of the latest attempt per location. Include cycle/location identifiers, status, product code/name/unit, expected quantity, counted quantity, and counted-minus-expected variance. For open attempts, include a stale indicator if a product was archived, a later stock movement exists, or current on-hand no longer matches the count snapshot. Formula-leading text is neutralized and responses are private/no-store. The export is read-only, includes counted and uncounted lines, and omits replaced historical attempts; those remain available in the ordinary stocktake history. Posting variances still uses the existing manager action and ledger flow.

This supports spreadsheet review without introducing a second reconciliation or stock-changing path. A `false` stale indicator is a check made while the export is generated; it is not a lock or guarantee that stock will remain unchanged afterward. It does not replace per-location worksheets or guarantee a canonical accounting record.
